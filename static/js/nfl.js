/**
 * nfl.js — NFL games and player props.
 *
 * The shadow-mode banner is rendered server-side and never hidden: the game
 * model is not making picks, and that has to be the first thing on the page
 * rather than a footnote under a list of confident-looking projections.
 */
"use strict";

const fmt = (v, d = 1) => (v === null || v === undefined ? "—" : Number(v).toFixed(d));

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".day-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".day-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const view = btn.dataset.view;
      document.getElementById("games-view").classList.toggle("hidden", view !== "games");
      document.getElementById("props-view").classList.toggle("hidden", view !== "props");
    });
  });
  loadGames();
  loadProps();
});

async function loadGames() {
  const el = document.getElementById("nfl-games-container");
  try {
    const res = await fetch("/api/nfl/games");
    const data = await res.json();
    if (!data.success) throw new Error(data.error || "request failed");

    document.getElementById("nfl-week-label").textContent =
      data.week ? `${data.season} Week ${data.week}` : "—";
    document.getElementById("nfl-games-count").textContent = data.games.length || "";

    if (!data.games.length) {
      // Returning nothing is a normal state, not an error, and the copy says so.
      el.innerHTML =
        '<p class="muted-text small">No games projected for this week. ' +
        "That is a valid result, not a loading failure.</p>";
      return;
    }
    el.innerHTML = data.games.map(gameCard).join("");
  } catch (err) {
    el.innerHTML = `<p class="muted-text small">Could not load games: ${err.message}</p>`;
  }
}

function gameCard(g) {
  const e = g.explanation || {};
  return `
    <div class="pick-row" style="display:block">
      <div class="pick-info">
        <div class="pick-name">${g.away_team} @ ${g.home_team}</div>
        <div class="pick-sub">
          Projected margin <strong>${fmt(g.projected_margin)}</strong> (home)
          · win probability ${fmt(g.win_probability * 100)}%
          ${g.closing_spread !== null && g.closing_spread !== undefined
            ? `· market ${fmt(g.closing_spread)} · difference ${fmt(g.difference)}`
            : ""}
        </div>
        <div class="pick-sub"><span class="value-badge avoid">shadow — no stake</span></div>
      </div>
      ${e.read ? `
      <details style="margin-top:.5rem">
        <summary class="muted-text small">Explanation</summary>
        <p class="small"><strong>The read.</strong> ${e.read}</p>
        <p class="small"><strong>Strongest counter-argument.</strong> ${e.counter_argument}</p>
        <p class="small"><strong>Falsifier.</strong> ${e.falsifier}</p>
      </details>` : ""}
    </div>`;
}

async function loadProps() {
  const el = document.getElementById("nfl-props-container");
  try {
    const res = await fetch("/api/nfl/props");
    const data = await res.json();
    if (!data.success) throw new Error(data.error || "request failed");

    document.getElementById("nfl-props-count").textContent = data.props.length || "";
    if (!data.props.length) {
      el.innerHTML =
        '<p class="muted-text small">No prop projections available. ' +
        "Zero is a valid week.</p>";
      return;
    }
    el.innerHTML = data.props.map(propCard).join("");
  } catch (err) {
    el.innerHTML = `<p class="muted-text small">Could not load props: ${err.message}</p>`;
  }
}

function propCard(p) {
  return `
    <div class="pick-row" style="display:block">
      <div class="pick-info">
        <div class="pick-name">${p.player} — ${p.stat.replace(/_/g, " ")}</div>
        <div class="pick-sub">
          ${p.team || ""}${p.game ? ` · ${p.game}` : ""}
        </div>
        <div class="pick-sub">
          Projection <strong>${fmt(p.mean, 2)}</strong>
          · ${p.distribution}
          ${p.line !== null && p.line !== undefined
            ? `· line ${fmt(p.line)} · P(over) ${fmt(p.prob_over * 100)}%` : ""}
        </div>
        ${p.is_provisional ? `
        <div class="pick-sub">
          <span class="value-badge avoid">provisional</span>
          <span class="muted-text small">${p.provisional_reason || ""}</span>
        </div>` : ""}
      </div>
    </div>`;
}
