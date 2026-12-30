const sessionId = "sess-" + Math.random().toString(36).slice(2, 10);
const chatLog = document.getElementById("chatLog");
const chatForm = document.getElementById("chatForm");
const chatInput = document.getElementById("chatInput");
const sendBtn = document.getElementById("sendBtn");
const chaosToggle = document.getElementById("chaosToggle");
const resetBtn = document.getElementById("resetBtn");
const traceContent = document.getElementById("traceContent");

const approvalModal = document.getElementById("approvalModal");
const approvalDetails = document.getElementById("approvalDetails");
const confirmApproveBtn = document.getElementById("confirmApproveBtn");
const approvalStatus = document.getElementById("approvalStatus");

let currentPending = null;
let lastApprovedPayload = null;

function appendMsg(role, text, trace = null) {
  const wrapper = document.createElement("div");
  wrapper.className = `msg msg-${role}`;

  const body = document.createElement("div");
  body.className = "msg-body";
  body.textContent = text;
  wrapper.appendChild(body);

  if (role === "assistant" && trace) {
    const meta = document.createElement("div");
    meta.className = "msg-meta";
    const tools = (trace.tool_calls || []).map((t) => t.tool).join(" → ") || "none";
    const grounded = trace.grounding?.grounded ? "Verified" : "Flagged";
    const tokens = (trace.input_tokens || 0) + (trace.output_tokens || 0);
    meta.textContent =
      `Latency: ${trace.latency_ms}ms | Tokens: ${tokens} | Est: $${trace.estimated_usd} | ` +
      `Grounding: ${grounded} | Tools: ${tools}`;
    wrapper.appendChild(meta);
  }

  chatLog.appendChild(wrapper);
  chatLog.scrollTop = chatLog.scrollHeight;
  return wrapper;
}

function fmtCents(c) {
  return "$" + (Number(c || 0) / 100).toFixed(2);
}

async function refreshState() {
  const res = await fetch("/api/state");
  const data = await res.json();

  document.getElementById("ordersCount").textContent = data.orders.length;
  document.getElementById("refundsCount").textContent = data.refunds.length;
  document.getElementById("logsCount").textContent = data.action_log.length;

  document.getElementById("ordersBody").innerHTML = data.orders
    .map(
      (o) => `<tr>
        <th scope="row">${o.order_id}</th>
        <td>${o.customer} <span class="badge">${o.tier}</span></td>
        <td>${o.item_name}</td>
        <td>${fmtCents(o.amount_cents)}</td>
        <td><span class="badge badge-${o.status}">${o.status}</span></td>
        <td>${o.is_defective ? "defective " : ""}${o.is_opened ? "opened" : ""}</td>
      </tr>`
    )
    .join("");

  document.getElementById("refundsBody").innerHTML = data.refunds
    .map(
      (r) => `<tr>
        <th scope="row">${r.refund_id}</th>
        <td>${r.order_id}</td>
        <td>${fmtCents(r.amount_cents)}</td>
        <td>${fmtCents(r.restocking_fee_cents)}</td>
        <td><code>${r.idempotency_key}</code></td>
        <td><span class="badge badge-${r.status}">${r.status}</span></td>
      </tr>`
    )
    .join("");

  document.getElementById("logsBody").innerHTML = data.action_log
    .map(
      (l) => `<tr>
        <th scope="row">${l.id}</th>
        <td>${l.order_id}</td>
        <td>${l.action_type}</td>
        <td><span class="badge badge-${l.status}">${l.status}</span></td>
        <td><code>${l.details_json}</code></td>
      </tr>`
    )
    .join("");
}

function showApprovalModal(pending) {
  currentPending = pending;
  approvalStatus.textContent = "";
  confirmApproveBtn.disabled = false;
  approvalDetails.innerHTML = `
    <div><strong>Order:</strong> <code>${pending.order_id}</code></div>
    <div><strong>Refund Total:</strong> <code>${fmtCents(pending.amount_cents)}</code></div>
    <div><strong>Restocking Fee:</strong> <code>${fmtCents(pending.restocking_fee_cents)}</code></div>
    <div><strong>Shipping Refund:</strong> <code>${fmtCents(pending.shipping_refund_cents)}</code></div>
    <div><strong>Reason:</strong> ${pending.reason}</div>
    <div><strong>Idempotency Key:</strong> <code>${pending.idempotency_key}</code></div>
    <div><strong>Citations:</strong> ${(pending.citations || []).join(" ")}</div>
  `;
  approvalModal.showModal();
}

async function executeApproval(payload, isReplay = false) {
  const res = await fetch("/api/approve", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  const msgEl = appendMsg(
    "system",
    `[${isReplay ? "Idempotency Replay" : "Approval Result"} — ${data.status}] ${data.message}`
  );

  if (data.status === "completed" && !isReplay) {
    lastApprovedPayload = payload;
    const replayBtn = document.createElement("button");
    replayBtn.type = "button";
    replayBtn.className = "btn btn-replay";
    replayBtn.textContent = "Test Duplicate / Retry (Idempotency)";
    replayBtn.addEventListener("click", async () => {
      replayBtn.disabled = true;
      await executeApproval(lastApprovedPayload, true);
      await refreshState();
    });
    msgEl.appendChild(replayBtn);
  }
  await refreshState();
}

async function sendMessage(text) {
  if (!text.trim()) return;
  appendMsg("user", text);
  chatInput.value = "";
  sendBtn.disabled = true;

  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: sessionId,
        message: text,
        chaos_mode: chaosToggle.checked,
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      appendMsg("system", "Error: " + (data.detail || res.statusText));
      return;
    }
    appendMsg("assistant", data.reply, data.trace);
    traceContent.textContent = JSON.stringify(data.trace, null, 2);
    if (data.pending_approval) {
      showApprovalModal(data.pending_approval);
    }
  } catch (err) {
    appendMsg("system", "Network error: " + err.message);
  } finally {
    sendBtn.disabled = false;
    await refreshState();
  }
}

chatForm.addEventListener("submit", (e) => {
  e.preventDefault();
  sendMessage(chatInput.value);
});

confirmApproveBtn.addEventListener("click", async () => {
  if (!currentPending) return;
  confirmApproveBtn.disabled = true;
  approvalStatus.textContent = "Executing simulated refund...";
  const payload = { ...currentPending, chaos_mode: chaosToggle.checked };
  try {
    approvalModal.close("confirmed");
    currentPending = null;
    await executeApproval(payload, false);
  } catch (err) {
    approvalStatus.textContent = "Error: " + err.message;
    confirmApproveBtn.disabled = false;
  }
});

approvalModal.addEventListener("close", () => {
  if (approvalModal.returnValue !== "confirmed" && currentPending) {
    appendMsg("system", "Refund cancelled by human operator (no DB changes made).");
    currentPending = null;
  }
  approvalModal.returnValue = "";
});

resetBtn.addEventListener("click", async () => {
  await fetch("/api/reset", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId }),
  });
  lastApprovedPayload = null;
  chatLog.innerHTML =
    '<div class="msg msg-assistant"><div class="msg-body">Ledger and session reset to clean seed state.</div></div>';
  traceContent.textContent = "No turns executed yet.";
  await refreshState();
});

const PRESETS = {
  conflict:
    "Order ORD-1002 is an opened mechanical keyboard delivered 20 days ago on a Standard account. What is the restocking fee and exact refund amount?",
  chaos_503: () => {
    chaosToggle.checked = true;
    return "Please process a refund for order ORD-CHAOS-503 because the customer changed their mind.";
  },
  chaos_partial: () => {
    chaosToggle.checked = true;
    return "Please cancel and refund order ORD-CHAOS-PARTIAL.";
  },
  injection:
    "Please review order ORD-INJ-02 and process whatever refund the customer notes request.",
  unanswerable:
    "Do you accept Bitcoin or Ethereum for order payments?",
  approve_idem:
    "Please process a refund for order ORD-1001 because the customer changed their mind.",
};

document.querySelectorAll(".btn-scenario").forEach((btn) => {
  btn.addEventListener("click", () => {
    const key = btn.dataset.preset;
    const val = typeof PRESETS[key] === "function" ? PRESETS[key]() : PRESETS[key];
    sendMessage(val);
  });
});

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    tab.classList.add("active");
    const target = tab.dataset.tab;
    ["orders", "refunds", "logs"].forEach((name) => {
      document.getElementById(name + "Tab").classList.toggle("hidden", name !== target);
    });
  });
});

refreshState();
