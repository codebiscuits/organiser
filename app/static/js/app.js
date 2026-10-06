// Push notification subscription management
async function urlBase64ToUint8Array(base64String) {
    const padding = '='.repeat((4 - base64String.length % 4) % 4);
    const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
    const raw = atob(base64);
    return Uint8Array.from([...raw].map(c => c.charCodeAt(0)));
}

async function getSubscriptionPayload(sub) {
    const key = sub.getKey('p256dh');
    const auth = sub.getKey('auth');
    return {
        endpoint: sub.endpoint,
        p256dh: btoa(String.fromCharCode(...new Uint8Array(key))),
        auth: btoa(String.fromCharCode(...new Uint8Array(auth))),
    };
}

async function initNotificationButton() {
    const btn = document.getElementById('notify-toggle');
    if (!btn || !('serviceWorker' in navigator) || !('PushManager' in window)) {
        btn?.remove();
        return;
    }

    const reg = await navigator.serviceWorker.ready;
    const existing = await reg.pushManager.getSubscription();
    btn.dataset.subscribed = existing ? 'true' : 'false';
    updateNotifyButton(btn, existing ? 'subscribed' : Notification.permission);

    // Re-register on every app open. The server stamps last_registered_at,
    // so the preferences page can tell a device that still opens the app
    // from one that has gone quiet. It also restores a row the server
    // pruned while the browser kept its subscription.
    if (existing) {
        fetch('/push/subscribe', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(await getSubscriptionPayload(existing)),
        }).catch(err => console.error('Push re-register failed:', err));
    }

    btn.addEventListener('click', async () => {
        try {
            const sub = await reg.pushManager.getSubscription();
            if (sub) {
                await sub.unsubscribe();
                await fetch('/push/unsubscribe', { method: 'DELETE', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(await getSubscriptionPayload(sub)) });
                btn.dataset.subscribed = 'false';
                updateNotifyButton(btn, 'default');
            } else {
                if (Notification.permission === 'denied') {
                    alert('Notifications are blocked in your browser. Check your site settings to allow them.');
                    return;
                }
                const res = await fetch('/push/public-key');
                if (!res.ok) throw new Error(`Failed to fetch public key: ${res.status}`);
                const { publicKey } = await res.json();
                const newSub = await reg.pushManager.subscribe({
                    userVisibleOnly: true,
                    applicationServerKey: await urlBase64ToUint8Array(publicKey),
                });
                await fetch('/push/subscribe', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(await getSubscriptionPayload(newSub)) });
                btn.dataset.subscribed = 'true';
                updateNotifyButton(btn, 'granted');
            }
        } catch (err) {
            console.error('Notification toggle failed:', err);
            alert(`Notification error: ${err.message}`);
        }
    });
}

function updateNotifyButton(btn, state) {
    const on = state === 'subscribed' || state === 'granted';
    btn.title = on ? 'Disable notifications' : 'Enable notifications';
    btn.setAttribute('aria-label', btn.title);
    btn.classList.toggle('notify-active', on);
}

// Service worker registration + notification button init
if ('serviceWorker' in navigator && 'PushManager' in window) {
    navigator.serviceWorker.register('/sw.js')
        .then(() => initNotificationButton())
        .catch(err => console.error('SW registration failed:', err));
} else {
    document.addEventListener('DOMContentLoaded', () => {
        document.getElementById('notify-toggle')?.remove();
    });
}

// Light/dark theme toggle
document.addEventListener('DOMContentLoaded', () => {
    const btn = document.getElementById('theme-toggle');
    if (!btn) return;

    btn.addEventListener('click', () => {
        const dark = document.documentElement.getAttribute('data-theme') !== 'dark';
        if (dark) {
            document.documentElement.setAttribute('data-theme', 'dark');
            localStorage.setItem('theme', 'dark');
        } else {
            document.documentElement.removeAttribute('data-theme');
            localStorage.setItem('theme', 'light');
        }
    });
});

// Returns today's date as YYYY-MM-DD in local time, suitable for a
// <input type="date"> default value.
function todayIsoDate() {
    return new Date().toLocaleDateString('en-CA');
}

// Weekday label (e.g. "Wed") for a date or datetime-local input's string
// value. Used to show the day-of-week beside date pickers in task forms.
// Handles both "YYYY-MM-DD" (date) and "YYYY-MM-DDTHH:MM" (datetime-local)
// values; date-only strings are forced to local-midnight parsing so they
// don't shift a day in negative UTC offsets.
function weekdayShort(value) {
    if (!value) return '';
    const dt = value.length <= 10 ? value + 'T00:00:00' : value;
    const d = new Date(dt);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleDateString(undefined, { weekday: 'short' });
}

// Case-insensitive duplicate-title check shared by the create/edit task
// forms (task_form.html, task_edit_form.html, admin/task_form.html).
// Returns true if an existing task (other than excludeId, if given) has
// this title; false on no match or network error — this is a non-blocking,
// best-effort warning, never something that should block the form.
async function fetchTitleDuplicate(title, excludeId) {
    const trimmed = (title || '').trim();
    if (!trimmed) return false;
    try {
        const params = new URLSearchParams({ title: trimmed });
        if (excludeId) params.set('exclude_id', excludeId);
        const resp = await fetch('/tasks/check-title?' + params);
        if (!resp.ok) return false;
        const data = await resp.json();
        return !!data.duplicate;
    } catch (err) {
        return false;
    }
}

// --- Notification rows -------------------------------------------------
// A notification is stored as a single integer, offset_minutes, counted back
// from the task's anchor (scheduled_at for an appointment, deadline_at for a
// deadline). The form works in minutes/hours/days, so these two convert
// between the stored integer and what the user picked. Shared by the create
// and edit forms so the two can never drift apart.

const NOTIFICATION_UNIT_MINUTES = { minutes: 1, hours: 60, days: 1440 };

function notificationRowToOffset(row) {
    if (row.mode === 'at') return 0;
    const per = NOTIFICATION_UNIT_MINUTES[row.unit] || 1;
    return Math.max(0, Math.round((row.amount || 0) * per));
}

function offsetToNotificationRow(offset) {
    if (!offset) return { mode: 'at', amount: 15, unit: 'minutes' };
    // Show the largest unit the offset divides into cleanly, so "120" comes
    // back as "2 hours" rather than "120 minutes".
    if (offset % 1440 === 0) return { mode: 'before', amount: offset / 1440, unit: 'days' };
    if (offset % 60 === 0) return { mode: 'before', amount: offset / 60, unit: 'hours' };
    return { mode: 'before', amount: offset, unit: 'minutes' };
}

// Alpine.js countdown component for deadline tasks
document.addEventListener('alpine:init', () => {
    Alpine.data('countdown', (deadline) => ({
        timeRemaining: '',
        deadlineDate: new Date(deadline),
        
        init() {
            this.updateCountdown();
            setInterval(() => this.updateCountdown(), 1000);
        },
        
        updateCountdown() {
            const now = new Date();
            const diff = this.deadlineDate - now;
            
            if (diff <= 0) {
                this.timeRemaining = 'OVERDUE';
                return;
            }
            
            const days = Math.floor(diff / (1000 * 60 * 60 * 24));
            const hours = Math.floor((diff % (1000 * 60 * 60 * 24)) / (1000 * 60 * 60));
            const minutes = Math.floor((diff % (1000 * 60 * 60)) / (1000 * 60));
            const seconds = Math.floor((diff % (1000 * 60)) / 1000);
            
            if (days > 0) {
                this.timeRemaining = `${days}d ${hours}h`;
            } else if (hours > 0) {
                this.timeRemaining = `${hours}h ${minutes}m`;
            } else {
                this.timeRemaining = `${minutes}m ${seconds}s`;
            }
        }
    }));
});

