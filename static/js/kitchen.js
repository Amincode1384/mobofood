// ===============================
// Midnight Kitchen — real-time dashboard
// ===============================

// ---- CSRF ----
function getCookie(name) {
    let cookieValue = null;
    if (document.cookie && document.cookie !== "") {
        for (let cookie of document.cookie.split(";")) {
            cookie = cookie.trim();
            if (cookie.startsWith(name + "=")) {
                cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
                break;
            }
        }
    }
    return cookieValue;
}
const csrftoken = getCookie("csrftoken");

// ---- state ----
const orders = new Map(); // id -> order object (server shape from serialize_order)
const missions = new Map(); // mission_uid -> mission object
// شناسهٔ سفارش‌هایی که تاکنون روی برد دیده شده‌اند (برای جلوگیری از
// اعلان تکراری و تشخیص سفارش‌های تازه در حالت polling/REST).
const knownOrderIds = new Set();
const notifiedOrderIds = new Set();
let initialSnapshotReceived = false;
let ws = null;
let wsAttempts = 0;
let pollingFallback = null;
const MAX_WS_ATTEMPTS_BEFORE_FALLBACK = 5;

// اختلاف ساعت مرورگر با سرور (میلی‌ثانیه). هر پاسخ سرور آن را تازه می‌کند تا
// شمارش معکوس به ساعت سیستم کاربر وابسته نباشد و همهٔ اپراتورها زمان یکسان ببینند.
let serverClockOffsetMs = 0;

function serverNowMs() {
    return Date.now() + serverClockOffsetMs;
}

// ===============================
// Toasts
// ===============================
function showToast(message, type) {
    const stack = document.getElementById("toastStack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = "kh-toast" + (type ? " " + type : "");
    el.innerHTML = `<i class="bi bi-${type === "error" ? "exclamation-triangle-fill" : "check-circle-fill"}"></i> ${message}`;
    stack.appendChild(el);
    setTimeout(() => el.remove(), 3400);
}

// ===============================
// Header clock
// ===============================
function updateClock() {
    const el = document.getElementById("headerClock");
    if (!el) return;
    el.textContent = new Date().toLocaleTimeString("fa-IR", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

// ===============================
// Connection status pill
// ===============================
function setConnStatus(state) {
    const pill = document.getElementById("connStatus");
    const text = document.getElementById("connStatusText");
    if (!pill || !text) return;
    pill.classList.remove("warn", "down");
    if (state === "live") {
        text.textContent = "زنده و متصل";
    } else if (state === "connecting") {
        pill.classList.add("warn");
        text.textContent = "در حال اتصال...";
    } else {
        pill.classList.add("down");
        text.textContent = "قطع — تلاش مجدد...";
    }
}

// ===============================
// WebSocket connection (with reconnect + polling fallback)
// ===============================
function connectWS() {
    setConnStatus(wsAttempts === 0 ? "connecting" : "down");

    const protocol = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${protocol}//${location.host}/ws/kitchen/`);

    ws.onopen = function () {
        wsAttempts = 0;
        setConnStatus("live");
        stopPollingFallback();
        ws.send(JSON.stringify({ action: "request_snapshot" }));
    };

    ws.onmessage = function (event) {
        let data;
        try { data = JSON.parse(event.data); } catch (e) { return; }
        handleServerEvent(data);
    };

    ws.onclose = function () {
        setConnStatus("down");
        scheduleReconnect();
    };

    ws.onerror = function () {
        try { ws.close(); } catch (e) { /* noop */ }
    };
}

function scheduleReconnect() {
    wsAttempts++;
    if (wsAttempts > MAX_WS_ATTEMPTS_BEFORE_FALLBACK) {
        startPollingFallback(true);
        // keep trying WS quietly in the background so we can drop the
        // fallback the moment it's available again
        setTimeout(connectWS, 15000);
        return;
    }
    const delay = Math.min(1000 * Math.pow(2, wsAttempts), 15000);
    setTimeout(connectWS, delay);
}

// دریافت دوره‌ای از REST. از همان لحظهٔ بارگذاری صفحه شروع می‌شود تا
// داشبورد حتی وقتی WebSocket در دسترس نیست (مثلاً سرور WSGI) بلافاصله
// داده نشان بدهد؛ به‌محض باز شدن سوکت، این حلقه متوقف می‌شود.
function startPollingFallback(showNotice) {
    if (pollingFallback) return;
    if (showNotice) {
        showToast("اتصال زنده برقرار نشد — حالت بروزرسانی دوره‌ای فعال شد.", "error");
    }
    pollingFallback = setInterval(() => { loadOrdersViaRest(); loadMissionsViaRest(); }, 4000);
    loadOrdersViaRest();
    loadMissionsViaRest();
}
function stopPollingFallback() {
    if (!pollingFallback) return;
    clearInterval(pollingFallback);
    pollingFallback = null;
}

async function loadOrdersViaRest() {
    try {
        const res = await fetch("/api/orders/");
        if (!res.ok) return;
        const list = await res.json();
        handleServerEvent({ event: "snapshot", orders: list });
    } catch (e) {
        console.error("REST fallback fetch failed:", e);
    }
}

async function loadMissionsViaRest() {
    try {
        const res = await fetch(
            "/api/missions/?status=queued&status=assigned&status=in_progress&status=failed"
        );
        if (!res.ok) return;
        const data = await res.json();
        if (data.success) {
            data.missions.forEach(m => upsertMission(m));
        }
    } catch (e) {
        console.error("REST missions fetch failed:", e);
    }
}

// ===============================
// Server event handling
// ===============================
function handleServerEvent(data) {
    if (!data || !data.event) return;

    if (data.event === "snapshot") {
        const seenOrders = new Set();
        (data.orders || []).forEach(order => {
            if (isBoardStatus(order.status)) {
                seenOrders.add(order.id);
                const isNew = !knownOrderIds.has(order.id);
                upsertOrder(order);
                // سفارش تازه: فقط بعد از اولین snapshot (تا سفارش‌های موجود
                // هنگام باز شدن صفحه اعلان ایجاد نکنند) اعلان بده.
                if (isNew && initialSnapshotReceived) {
                    notifyNewOrder(order);
                }
                knownOrderIds.add(order.id);
            }
        });
        // remove any cards we're showing that the snapshot no longer includes
        Array.from(orders.keys()).forEach(id => {
            if (!seenOrders.has(id)) {
                removeOrder(id);
                knownOrderIds.delete(id);
            }
        });
        if (!initialSnapshotReceived) initialSnapshotReceived = true;

        // load missions if included in snapshot
        if (data.missions) {
            data.missions.forEach(m => upsertMission(m));
        }
        return;
    }

    if (data.event === "new_order") {
        const order = data.order || {};
        if (!knownOrderIds.has(order.id)) {
            knownOrderIds.add(order.id);
        }
        upsertOrder(order);
        notifyNewOrder(order);
        return;
    }

    if (data.event === "order_updated") {
        const order = data.order;
        if (isBoardStatus(order.status)) {
            upsertOrder(order);
        } else {
            removeOrder(order.id);
        }
        return;
    }

    if (data.event === "order_removed") {
        removeOrder(data.order_id);
    }

    if (data.event === "mission_updated") {
        upsertMission(data.mission);
    }
}

// A short synthesized beep — no audio file dependency, and gracefully
// no-ops if the browser blocks autoplay before any user interaction.
function beep() {
    try {
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.frequency.value = 880;
        gain.gain.setValueAtTime(0.15, ctx.currentTime);
        gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.35);
        osc.connect(gain).connect(ctx.destination);
        osc.start();
        osc.stop(ctx.currentTime + 0.35);
    } catch (e) { /* ignore — non-critical */ }
}

// اعلان ثبت سفارش جدید همراه با صدا (برای هر دو حالت WebSocket و polling).
function notifyNewOrder(order) {
    if (!order || notifiedOrderIds.has(order.id)) return;
    notifiedOrderIds.add(order.id);
    beep();
    const customerName = (order.customer_name && String(order.customer_name).trim())
        ? String(order.customer_name).trim()
        : "مشتری";
    const foodNames = (order.items || [])
        .map(i => i && i.name ? i.name + (Number(i.quantity) > 1 ? ` ×${i.quantity}` : "") : "")
        .filter(Boolean)
        .join("، ");
    const foods = foodNames || "غذا";
    showToast(
        `مشتری عزیر به نام ${customerName} غذا ${foods} برای میز ${order.table} سفارش داده‌اند`,
        "success"
    );
}

// ===============================
// Rendering — only the affected card is touched, never a full re-render
// ===============================
// وضعیت‌هایی که روی برد آشپزخانه دیده می‌شوند.
// cooking → ready → sent → awaiting_confirmation
// ستون «سفارش‌های جدید» حذف شده است؛ سفارش تازه سرور مستقیم وارد
// «در حال آماده‌سازی» می‌شود، پس سفارشِ new فقط در دادهٔ قدیمی می‌تواند باشد.
const BOARD_STATUSES = ["cooking", "ready", "sent", "awaiting_confirmation"];

function isBoardStatus(status) {
    return BOARD_STATUSES.includes(status);
}

function cardSkin(status) {
    if (status === "cooking") return "cooking";
    if (status === "ready") return "ready";
    if (status === "sent") return "sent";
    return "waiting";
}

function columnForStatus(status) {
    if (status === "cooking") return document.getElementById("colCooking");
    if (status === "ready") return document.getElementById("colReady");
    if (status === "sent") return document.getElementById("colSent");
    if (status === "awaiting_confirmation") return document.getElementById("colWaiting");
    return null;
}

function missionColumn() {
    return document.getElementById("colMissions");
}

function missionStatusClass(status) {
    if (status === "pending") return "pending";
    if (status === "queued") return "pending";
    if (status === "assigned") return "assigned";
    if (status === "in_progress") return "in_progress";
    if (status === "completed") return "completed";
    if (status === "failed") return "failed";
    if (status === "cancelled") return "cancelled";
    return "";
}

function upsertOrder(order) {
    // لنگر کردن شمارش معکوس به ساعت سرور (نه ساعت این مرورگر).
    if (order.server_now) {
        const serverMs = Date.parse(order.server_now);
        if (!Number.isNaN(serverMs)) serverClockOffsetMs = serverMs - Date.now();
    }

    const prev = orders.get(order.id);
    orders.set(order.id, order);

    const targetCol = columnForStatus(order.status);
    if (!targetCol) { removeOrder(order.id); return; }

    let card = document.getElementById("order-" + order.id);
    const statusChanged = !prev || prev.status !== order.status;

    if (card && statusChanged) {
        // moved between columns — rebuild in the right place
        card.remove();
        card = null;
    }

    if (!card) {
        card = buildOrderCard(order);
        targetCol.prepend(card);
        clearEmptyState(targetCol);
    } else {
        updateOrderCard(card, order);
    }

    refreshCounts();
}

function removeOrder(id) {
    if (!orders.has(id)) return;
    orders.delete(id);
    knownOrderIds.delete(id);
    const card = document.getElementById("order-" + id);
    if (card) card.remove();
    refreshCounts();
}

function refreshCounts() {
    ["cooking", "ready", "sent", "waiting"].forEach(key => {
        const col = document.getElementById("col" + key.charAt(0).toUpperCase() + key.slice(1));
        const countEl = document.getElementById("count" + key.charAt(0).toUpperCase() + key.slice(1));
        if (!col || !countEl) return;
        const count = col.querySelectorAll(".order-card").length;
        countEl.textContent = count;
        if (count === 0 && !col.querySelector(".kh-empty")) {
            const emptyText = {
                cooking: "چیزی در حال پخت نیست",
                ready: "سفارشی آمادهٔ ارسال نیست",
                sent: "سفارشی در مسیر ارسال نیست",
                waiting: "سفارشی منتظر تأیید نیست"
            }[key];
            col.innerHTML = `<div class="kh-empty">${emptyText}</div>`;
        }
    });
}

function clearEmptyState(col) {
    const empty = col.querySelector(".kh-empty");
    if (empty) empty.remove();
}

function itemsHtml(order) {
    return (order.items || []).map(i => `🍽 ${i.name} <span>× ${i.quantity}</span>`).join("<br>");
}

// مهلت آماده‌سازی کل سفارش = Σ (زمان هر غذا × تعداد) از لحظهٔ شروع پخت.
// سرور همان را در eta_at می‌فرستد؛ اگر نبود، همین‌جا حساب می‌شود.
function orderCookingEtaIso(order) {
    if (order.eta_at) return order.eta_at;
    const startedMs = order.cooking_started_at ? new Date(order.cooking_started_at).getTime() : serverNowMs();
    const totalMinutes = (order.items || []).reduce(
        (sum, i) => sum + (Number(i.cooking_minutes) || 0) * (Number(i.quantity) || 0),
        0
    );
    return new Date(startedMs + totalMinutes * 60000).toISOString();
}

function formatMMSS(seconds) {
    seconds = Math.max(0, Math.floor(seconds));
    const m = Math.floor(seconds / 60);
    const s = seconds % 60;
    return String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
}

function buildOrderCard(order) {
    const card = document.createElement("div");
    card.id = "order-" + order.id;
    card.className = "order-card " + cardSkin(order.status);
    card.dataset.orderId = order.id;
    fillCardContent(card, order);
    return card;
}

function updateOrderCard(card, order) {
    card.className = "order-card " + cardSkin(order.status)
        + (order.status === "awaiting_confirmation" && order.customer_confirmed === false ? " alert" : "");
    fillCardContent(card, order);
}

function fillCardContent(card, order) {
    const nameLine = order.customer_name ? `<div class="oc-name"><i class="bi bi-person"></i> ${order.customer_name}</div>` : "";

    if (order.status === "cooking") {
        // جای دکمهٔ «آماده شد»: جمع زمان آماده‌سازی غذاها به شکل شمارش معکوس.
        // با رسیدن به صفر، سفارش خودکار به ستون «آمادهٔ ارسال» می‌رود.
        const etaIso = orderCookingEtaIso(order);
        const remaining = Math.max(0, Math.floor((new Date(etaIso).getTime() - serverNowMs()) / 1000));
        card.innerHTML = `
            <div class="oc-head"><span class="oc-id">سفارش #${order.id}</span><span class="oc-badge cooking">در حال آماده‌سازی</span></div>
            <div class="oc-table"><i class="bi bi-grid-3x3-gap-fill"></i>میز ${order.table}</div>
            ${nameLine}
            <div class="oc-items">${itemsHtml(order)}</div>
            <div class="oc-total-cook">
                <span class="otc-label"><i class="bi bi-hourglass-split"></i> جمع زمان آماده‌سازی</span>
                <span class="timer-digits mono" data-eta="${etaIso}" data-auto-ready="${order.id}">${formatMMSS(remaining)}</span>
            </div>
        `;
        return;
    }

    if (order.status === "ready") {
        const autoSendIso = order.auto_send_at || null;
        const autoSendBlock = autoSendIso ? `
            <div class="oc-total-cook">
                <span class="otc-label"><i class="bi bi-robot"></i> ارسال خودکار</span>
                <span class="timer-digits mono" data-eta="${autoSendIso}" data-auto-send="${order.id}">${formatMMSS(Math.max(0, Math.floor((new Date(autoSendIso).getTime() - serverNowMs()) / 1000)))}</span>
            </div>
        ` : `<div class="dispatch-msg"><i class="bi bi-hourglass-split"></i> در انتظار خالی شدن اسلات ارسال...</div>`;
        card.innerHTML = `
            <div class="oc-head"><span class="oc-id">سفارش #${order.id}</span><span class="oc-badge ready">آماده تحویل</span></div>
            <div class="oc-table"><i class="bi bi-grid-3x3-gap-fill"></i>میز ${order.table}</div>
            ${nameLine}
            <div class="oc-items">${itemsHtml(order)}</div>
            <div class="oc-total">${Number(order.total).toLocaleString()} تومان</div>
            <div class="dispatch-msg"><i class="bi bi-check2-circle"></i> غذا آماده است — هنوز تحویل نشده</div>
            ${autoSendBlock}
        `;
        return;
    }

    if (order.status === "sent") {
        card.innerHTML = `
            <div class="oc-head"><span class="oc-id">سفارش #${order.id}</span><span class="oc-badge sent">ارسال‌شده</span></div>
            <div class="oc-table"><i class="bi bi-grid-3x3-gap-fill"></i>میز ${order.table}</div>
            ${nameLine}
            <div class="oc-items">${itemsHtml(order)}</div>
            <div class="dispatch-msg"><i class="bi bi-robot"></i> ربات در مسیر میز ${order.table} — منتظر تأیید تحویل</div>
        `;
        return;
    }

    if (order.status === "awaiting_confirmation") {
        const alertBox = order.customer_confirmed === false ? `
            <div class="waiting-alert">
                <div class="wa-title"><i class="bi bi-exclamation-triangle-fill"></i> مشتری گفته سفارش نرسیده!</div>
                <div class="wa-actions">
                    <button class="btn-huge btn-retry" onclick="resolveIssue(${order.id}, 'retry')"><i class="bi bi-arrow-repeat"></i> دوباره ارسال کن</button>
                    <button class="btn-huge btn-mark-done" onclick="resolveIssue(${order.id}, 'done')"><i class="bi bi-check2"></i> تحویل‌شده علامت بزن</button>
                </div>
            </div>
        ` : `
            <div class="waiting-msg"><i class="bi bi-hourglass-split"></i> در انتظار پاسخ مشتری...</div>
        `;

        card.innerHTML = `
            <div class="oc-head"><span class="oc-id">سفارش #${order.id}</span><span class="oc-badge waiting">منتظر تأیید</span></div>
            <div class="oc-table"><i class="bi bi-grid-3x3-gap-fill"></i>میز ${order.table}</div>
            ${nameLine}
            <div class="oc-items">${itemsHtml(order)}</div>
            ${alertBox}
        `;
    }
}

// ===============================
// Mission rendering
// ===============================

function buildMissionCard(mission) {
    const card = document.createElement("div");
    card.id = "mission-" + mission.mission_uid;
    card.className = "mission-card mission-card-" + missionStatusClass(mission.status);
    card.dataset.missionUid = mission.mission_uid;
    fillMissionCardContent(card, mission);
    return card;
}

function updateMissionCard(card, mission) {
    card.className = "mission-card mission-card-" + missionStatusClass(mission.status);
    fillMissionCardContent(card, mission);
}

function fillMissionCardContent(card, mission) {
    // وضعیت‌ها به ترتیب واقعی چرخه: صف → فرمان ارسال‌شده → حرکت → رسیدن.
    const statusLabel = {
        "pending": "در انتظار",
        "queued": "در صف ارسال",
        "assigned": "فرمان ارسال شد",
        "in_progress": "ربات در حال حرکت",
        "completed": "به مقصد رسید",
        "failed": "خطای ارتباط با ربات",
        "cancelled": "لغو شده",
    }[mission.status] || mission.status;

    const errorText = mission.error_message
        ? `<div class="mc-error">${mission.error_message}</div>`
        : "";

    card.innerHTML = `
        <div class="mc-head">
            <span class="mc-code mono">${mission.mission_code}</span>
            <span class="mc-badge mc-badge-${missionStatusClass(mission.status)}">${statusLabel}</span>
        </div>
        <div class="mc-dest"><i class="bi bi-geo-alt-fill"></i> میز ${mission.destination_table}</div>
        <div class="mc-order">
            <span class="mc-order-label">سفارش</span>
            <span class="mc-order-id mono">#${mission.order_id}</span>
        </div>
        <div class="mc-table">شماره میز: ${mission.order_table}</div>
        ${mission.robot_id ? `<div class="mc-robot"><i class="bi bi-robot"></i> ربات: ${mission.robot_id}</div>` : ""}
        ${errorText}
        <div class="mc-time">
            ایجاد: ${new Date(mission.created_at).toLocaleTimeString("fa-IR", {hour:"2-digit", minute:"2-digit"})}
        </div>
    `;
}

function upsertMission(mission) {
    const prev = missions.get(mission.mission_uid);
    missions.set(mission.mission_uid, mission);

    const col = missionColumn();
    if (!col) return;

    let card = document.getElementById("mission-" + mission.mission_uid);
    const statusChanged = !prev || prev.status !== mission.status;

    if (card && statusChanged) {
        card.remove();
        card = null;
    }

    if (!card) {
        card = buildMissionCard(mission);
        col.prepend(card);
        clearEmptyState(col);
    } else {
        updateMissionCard(card, mission);
    }

    refreshMissionCount();
}

function removeMission(missionUid) {
    if (!missions.has(missionUid)) return;
    missions.delete(missionUid);
    const card = document.getElementById("mission-" + missionUid);
    if (card) card.remove();
    refreshMissionCount();
}

function refreshMissionCount() {
    const col = missionColumn();
    const countEl = document.getElementById("countMissions");
    if (!col || !countEl) return;
    const count = col.querySelectorAll(".mission-card").length;
    countEl.textContent = count;
    if (count === 0 && !col.querySelector(".kh-empty")) {
        col.innerHTML = `<div class="kh-empty">مأموریتی برای ربات وجود ندارد</div>`;
    }
}

// ===============================
// Local per-second countdown (purely visual — server is authoritative
// and will broadcast order_updated the moment a timer actually expires)
// ===============================
// سفارش‌هایی که برایشان «آماده شد» خودکار فرستادیم (جلوگیری از درخواست تکراری)
const autoReadySent = new Set();
// سفارش‌هایی که برایشان «ارسال خودکار» فرستادیم (جلوگیری از درخواست تکراری)
const autoSendSent = new Set();

function tickTimers() {
    document.querySelectorAll('.timer-digits[data-eta]').forEach(el => {
        const eta = el.dataset.eta;
        if (!eta) return;
        const remaining = Math.max(0, Math.floor((new Date(eta).getTime() - serverNowMs()) / 1000));
        el.textContent = formatMMSS(remaining);
        el.classList.toggle("urgent", remaining <= 30);

        // پایان زمان آماده‌سازی → سفارش خودکار به «آمادهٔ ارسال» می‌رود
        const readyId = el.dataset.autoReady;
        if (remaining === 0 && readyId && !autoReadySent.has(readyId)) {
            autoReadySent.add(readyId);
            markOrderReady(readyId);
        }

        // پایان تایمر ۲ دقیقهٔ ارسال خودکار → سفارش به «ارسال‌شده» می‌رود
        const sendId = el.dataset.autoSend;
        if (remaining === 0 && sendId && !autoSendSent.has(sendId)) {
            autoSendSent.add(sendId);
            sendToRobot(sendId);
        }
    });
}
setInterval(tickTimers, 1000);

// ===============================
// Actions
// ===============================
async function postAction(url, body) {
    try {
        const res = await fetch(url, {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-CSRFToken": csrftoken },
            body: JSON.stringify(body || {})
        });
        const data = await res.json();
        if (!data.success) {
            showToast(data.error || "عملیات انجام نشد.", "error");
        } else {
            // بازخورد موفقیت فقط پس از تأیید سرور (نه روی خوش‌بینی)
            showToast(data.message || "وضعیت سفارش به‌روزرسانی شد.", "success");
        }
        return data;
    } catch (e) {
        console.error(e);
        showToast("خطا در ارتباط با سرور.", "error");
        return { success: false };
    }
}

// پایان تایمر آماده‌سازی (خودکار یا دستی) → ستون «آماده / در حال ارسال»
function markOrderReady(id) { postAction(`/api/orders/${id}/ready/`); }

// ارسال با ربات → وضعیت sent (هنوز تحویل‌شده محسوب نمی‌شود)
function sendToRobot(id) { postAction(`/api/orders/${id}/send/`); }
function resolveIssue(id, action) { postAction(`/api/orders/${id}/resolve/`, { action: action }); }

// ===============================
// Boot
// ===============================
document.addEventListener("DOMContentLoaded", function () {
    updateClock();
    setInterval(updateClock, 1000);
    // اول داده را از REST بگیر تا برد هیچ‌وقت خالی نماند؛ سوکت فقط
    // بروزرسانی‌ها را سریع‌تر می‌رساند.
    startPollingFallback(false);
    connectWS();
});