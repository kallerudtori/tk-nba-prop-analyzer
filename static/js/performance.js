/**
 * performance.js — the tab that says whether any of this works.
 *
 * Built around one rule: never show a number without the context that makes
 * it honest. Every hit rate carries its interval, every provisional model
 * says so, and a missing closing snapshot is reported rather than averaged
 * in as zero.
 */
"use strict";

const pct = (v, digits = 1) =>
  v === null || v === undefined ? "—" : `${(v * 100).toFixed(digits)}%`;
const num = (v, digits = 3) =>
  v === null || v === undefined ? "—" : Number(v).toFixed(digits);

function tile(label, value, sub, tone) {
  return `
    <div class="summary-row">
      <span class="summary-label">${label}</span>
      <span class="summary-value ${tone || ""}">${value}</span>
      ${sub ? `<span class="muted-text small">${sub}</span>` : ""}
    </div>`;
}

async function load() {
  let data;
  try {
    const res = await fetch("/api/performance");
    data = await res.json();
    if (!data.success) throw new Error(data.error || "request failed");
  } catch (err) {
    document.getElementById("mode-title").textContent = "Unavailable";
    document.getElementById("mode-detail").textContent =
      `Could not load performance data: ${err.message}`;
    return;
  }

  renderMode(data);
  renderClv(data.clv, data.notes);
  renderCalibration(data.calibration);
  renderBuckets(data.by_confidence, data.by_market);
  renderChangelog(data.changelog);
  renderCredits(data.credits);
}

function renderMode(data) {
  const cal = data.calibration || {};
  const provisional = cal.is_provisional !== false;
  document.getElementById("mode-title").textContent = provisional
    ? "Shadow mode — capturing CLV, recommending no stakes"
    : "Live — calibrated, staking enabled";
  document.getElementById("mode-detail").textContent = provisional
    ? `Calibration is provisional at n=${cal.n ?? 0}. Kelly stakes are scaled `
      + `to zero and confidence labels read "provisional" because they have `
      + `not been checked against outcomes yet. This is the correct state for `
      + `a model with no graded history, not a fault.`
    : `Calibration error ${num(cal.calibration_error, 4)} over n=${cal.n}. `
      + `Kelly scale ${num(cal.calibration_scale, 2)}.`;
}

function renderClv(clv, notes) {
  clv = clv || {};
  const beat = clv.beat_close_rate;
  const tone = beat === null || beat === undefined ? "" : beat > 0.5 ? "positive" : "negative";
  document.getElementById("clv-summary").innerHTML =
    tile("Picks with a closing snapshot", clv.n ?? 0) +
    tile("Mean CLV (points)", num(clv.mean_clv_points, 3), null, tone) +
    tile("Beat the close", pct(beat), "above 50% over a real sample is the signal", tone) +
    tile("Mean CLV (probability)", num(clv.mean_clv_prob, 5)) +
    (notes || []).map((n) => tile("Note", "", n)).join("");
}

function renderCalibration(cal) {
  cal = cal || {};
  document.getElementById("calibration-summary").innerHTML =
    tile("Graded predictions", cal.n ?? 0) +
    tile("Brier score", num(cal.brier, 5), "0.25 = coin flip") +
    tile("Calibration error", num(cal.calibration_error, 4),
         "mean gap between stated and observed") +
    tile("Kelly scale", num(cal.calibration_scale, 2),
         cal.is_provisional === false ? null
           : "zero while provisional — Kelly on an unchecked model overbets");

  const bins = (cal.reliability || []).filter((b) => b.n > 0);
  const canvas = document.getElementById("reliability-chart");
  if (!bins.length || !canvas || typeof Chart === "undefined") return;

  new Chart(canvas, {
    type: "line",
    data: {
      labels: bins.map((b) => `${pct(b.lower, 0)}–${pct(b.upper, 0)}`),
      datasets: [
        {
          label: "Observed",
          data: bins.map((b) => b.observed_rate),
          borderColor: "#00d68f",
          backgroundColor: "rgba(0,214,143,0.12)",
          tension: 0.25,
        },
        {
          label: "Perfect calibration",
          data: bins.map((b) => b.mean_predicted),
          borderColor: "#7a8fb5",
          borderDash: [6, 4],
          pointRadius: 0,
        },
      ],
    },
    options: {
      plugins: { legend: { labels: { color: "#7a8fb5" } } },
      scales: {
        y: { min: 0, max: 1, ticks: { color: "#7a8fb5" } },
        x: { ticks: { color: "#7a8fb5" } },
      },
    },
  });
}

function renderBuckets(byConfidence, byMarket) {
  const section = (title, buckets) => {
    const entries = Object.entries(buckets || {});
    if (!entries.length) return "";
    const rows = entries
      .sort((a, b) => b[1].n - a[1].n)
      .map(([key, v]) => {
        const [lo, hi] = v.ci || [0, 1];
        // An interval spanning 50% means the bucket proves nothing yet.
        const inconclusive = lo < 0.5 && hi > 0.5;
        return `
          <div class="pick-row">
            <div class="pick-info">
              <div class="pick-name">${key}</div>
              <div class="pick-sub">
                ${v.wins}-${v.n - v.wins}
                · 95% CI [${pct(lo)}, ${pct(hi)}]
                ${inconclusive ? '· <span class="muted-text">includes a coin flip</span>' : ""}
              </div>
            </div>
            <span class="pick-edge">${pct(v.hit_rate)}</span>
          </div>`;
      })
      .join("");
    return `<h3 class="muted-text small">${title}</h3>${rows}`;
  };

  const html = section("By confidence tier", byConfidence) +
               section("By market", byMarket);
  document.getElementById("buckets-container").innerHTML =
    html || '<p class="muted-text small">No graded picks yet.</p>';
}

function renderChangelog(entries) {
  const el = document.getElementById("changelog-container");
  if (!entries || !entries.length) {
    el.innerHTML = '<p class="muted-text small">No model changes recorded yet.</p>';
    return;
  }
  el.innerHTML = entries
    .map(
      (e) => `
      <div class="pick-row">
        <div class="pick-info">
          <div class="pick-name">${e.event} — ${e.summary}</div>
          <div class="pick-sub">${new Date(e.created_at).toLocaleString()}</div>
        </div>
      </div>`
    )
    .join("");
}

function renderCredits(credits) {
  credits = credits || {};
  const frac = credits.fraction_used;
  const tone = frac >= 0.7 ? "negative" : "positive";
  document.getElementById("credit-summary").innerHTML =
    tile("Month", credits.month || "—") +
    tile("Used", `${credits.used ?? 0} / ${credits.ceiling ?? 0}`, null, tone) +
    tile("Remaining", credits.remaining ?? "—") +
    tile("Alert threshold", pct(credits.alert_threshold, 0),
         credits.over_alert_threshold ? "⚠️ exceeded" : null,
         credits.over_alert_threshold ? "negative" : "");

  const badge = document.getElementById("credit-badge");
  if (badge && credits.used !== undefined) {
    badge.classList.remove("hidden");
    document.getElementById("credit-text").textContent =
      `${credits.remaining} credits left`;
  }
}

document.addEventListener("DOMContentLoaded", load);
