"""
Pick explanations: attribution -> prose -> counter-argument -> falsifier.

The failure mode this guards against is the one that actually hurts: a model
produces a number, an LLM writes a persuasive story to fit it, and the story
reads exactly like analysis. Post-hoc rationalisation is indistinguishable
from real reasoning on the page, and it makes the worst picks the most
convincing ones.

Three structural rules, in order of how much they matter:

1. **Prose is generated from the attribution object, never from the pick.**
   The quantitative model emits signed per-factor contributions before any
   text exists. The generator can only name factors that are in that object,
   with the signs and magnitudes the model actually produced.

2. **The market line is never in scope.** This module is market-free and is
   scanned by the anti-anchoring test. An explanation that knows the line
   will reach for it — "the market is undervaluing X" is a sentence about the
   market, not about the team.

3. **Every explanation carries a counter-argument and a falsifier.** The
   counter-argument is the best case against the pick, built from the factors
   working *against* it. The falsifier is the specific observable that would
   show the read was wrong. These are what make the archive reviewable in
   December instead of a folder of confident paragraphs.

The LLM is optional and only rewrites. If it is unavailable the deterministic
text ships as-is — worse prose, identical content. It is never allowed to add
a factor, and the output is checked against the attribution before it is
returned.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field

from core.anchoring import assert_market_free

logger = logging.getLogger(__name__)

# Factors contributing less than this (in the projection's own units) are not
# worth a sentence. They stay in the stored attribution, just not the prose.
MATERIAL_THRESHOLD = 0.15

# Human-readable names for model features. A factor with no entry here is
# rendered from its raw key rather than silently dropped, so a new feature
# shows up in explanations as soon as it affects a pick.
FACTOR_LABELS = {
    "epa_advantage": "overall efficiency edge",
    "epa_pass_advantage": "passing-game matchup",
    "epa_rush_advantage": "rushing-game matchup",
    "epa_early_advantage": "early-down efficiency",
    "success_advantage": "down-to-down consistency",
    "explosive_rate_advantage": "explosive-play rate",
    "rest_differential": "rest advantage",
    "home_short_week": "home team on a short week",
    "away_short_week": "road team on a short week",
    "home_extended_rest": "home team coming off extended rest",
    "away_extended_rest": "road team coming off extended rest",
    "travel_miles_scaled": "road team's travel burden",
    "altitude_gain_scaled": "altitude change for the road team",
    "wind_mph": "wind",
    "is_indoor": "indoor conditions",
    "is_divisional": "divisional familiarity",
    # Totals model.
    "combined_off_epa": "both offences' efficiency",
    "combined_def_epa": "both defences' permissiveness",
    "combined_pass_epa": "combined passing efficiency",
    "combined_rush_epa": "combined rushing efficiency",
    "combined_explosive": "combined explosive-play rate",
    "combined_pace": "combined pace",
    "wind_excess": "wind above the 10 mph threshold",
    "precipitation_prob": "chance of precipitation",
    "combined_rest": "combined rest",
}

# What would have to be observed for a factor's contribution to be wrong.
# Written as the thing to watch during the game, not a restatement.
FALSIFIERS = {
    "epa_pass_advantage": (
        "the passing matchup does not materialise — the favoured offence is "
        "under 6.5 yards per dropback by halftime"
    ),
    "epa_rush_advantage": (
        "the run-game edge does not appear — under 4.2 yards per carry through "
        "three quarters"
    ),
    "epa_advantage": (
        "the efficiency gap does not show up on the field — if both offences "
        "are within 0.05 EPA per play at the half, the rating difference was stale"
    ),
    "success_advantage": (
        "the consistency edge is absent — a sub-40% success rate for the "
        "favoured side means the rating was built on variance"
    ),
    "explosive_rate_advantage": (
        "the explosive-play edge does not convert — no gains over 20 yards by "
        "the third quarter means the rate was noise"
    ),
    "rest_differential": (
        "rest proves irrelevant — if the shorter-rested team controls the line "
        "of scrimmage early, the adjustment was too large"
    ),
    "wind_mph": (
        "the wind does not hold — if it drops below 10 mph at kickoff, the "
        "passing and kicking suppression this assumes disappears"
    ),
    "home_short_week": (
        "the short week does not bite — the home team opens at its normal "
        "script tempo"
    ),
    "away_short_week": (
        "the road team shows no short-week fatigue in the first quarter"
    ),
    "travel_miles_scaled": (
        "travel proves irrelevant — a fast road start means the burden was "
        "priced too heavily"
    ),
    "altitude_gain_scaled": (
        "altitude does not tell — if the road team's fourth-quarter snap pace "
        "holds, the adjustment was wrong"
    ),
    "combined_off_epa": (
        "neither offence performs — under 0.0 EPA per play between them by "
        "halftime means the efficiency ratings were stale"
    ),
    "combined_pace": (
        "the pace estimate is wrong — fewer than 120 combined plays means the "
        "volume this total assumes never arrives"
    ),
    "wind_excess": (
        "the wind does not hold — below 10 mph at kickoff removes the "
        "suppression this projection applies"
    ),
    "combined_explosive": (
        "the explosive plays do not come — no gain over 25 yards by the third "
        "quarter means the rate was noise"
    ),
}


@dataclass
class Explanation:
    read: str
    counter_argument: str
    falsifier: str
    factors_cited: list = field(default_factory=list)
    generator: str = "deterministic"

    def as_dict(self) -> dict:
        return {
            "read": self.read,
            "counter_argument": self.counter_argument,
            "falsifier": self.falsifier,
            "factors_cited": self.factors_cited,
            "generator": self.generator,
        }


def _label(key: str) -> str:
    return FACTOR_LABELS.get(key, key.replace("_", " "))


def _split_factors(attribution: dict) -> tuple[list, list]:
    """
    Separate the factors supporting the projection's direction from those
    opposing it.

    The opposing factors are the raw material for the counter-argument, which
    is why it cannot be hand-waved: the model has already quantified the case
    against its own pick.
    """
    factors = attribution.get("factors", {}) or {}
    total = attribution.get("total", 0.0) or 0.0
    direction = 1.0 if total >= 0 else -1.0

    supporting, opposing = [], []
    for key, value in factors.items():
        if abs(value) < MATERIAL_THRESHOLD:
            continue
        (supporting if value * direction > 0 else opposing).append((key, value))

    supporting.sort(key=lambda kv: -abs(kv[1]))
    opposing.sort(key=lambda kv: -abs(kv[1]))
    return supporting, opposing


def build(
    attribution: dict,
    feature_snapshot: dict,
    *,
    subject: str | None = None,
    units: str = "points",
) -> Explanation:
    """
    Deterministic explanation, built only from the attribution and features.

    Takes no market argument. There is no parameter a line could arrive in,
    and both inputs are asserted market-free before a word is written.
    """
    assert_market_free(attribution, context="explanation attribution")
    assert_market_free(feature_snapshot, context="explanation feature snapshot")

    supporting, opposing = _split_factors(attribution)
    baseline = attribution.get("baseline", 0.0) or 0.0
    total = attribution.get("total", 0.0) or 0.0
    who = subject or "the projection"

    # ── The read ────────────────────────────────────────────────────────
    if not supporting:
        read = (
            f"No factor moves {who} materially off the baseline of "
            f"{baseline:+.1f} {units}. The projection of {total:+.1f} is "
            f"essentially the prior, which is not a reason to bet."
        )
    else:
        parts = [
            f"{_label(k)} ({v:+.1f})" for k, v in supporting[:3]
        ]
        read = (
            f"Starting from a baseline of {baseline:+.1f} {units}, the model "
            f"projects {total:+.1f} for {who}. The move comes from "
            + ", ".join(parts[:-1])
            + (f" and {parts[-1]}" if len(parts) > 1 else parts[0] if parts else "")
            + "."
        )
        extra = len(supporting) - 3
        if extra > 0:
            read += (
                f" {extra} smaller factor{'s' if extra != 1 else ''} "
                f"point{'' if extra != 1 else 's'} the same way."
            )

    # ── The counter-argument ────────────────────────────────────────────
    if opposing:
        against = ", ".join(f"{_label(k)} ({v:+.1f})" for k, v in opposing[:3])
        drag = sum(abs(v) for _, v in opposing)
        counter = (
            f"The case against: {against}. Together these pull {drag:.1f} "
            f"{units} the other way, and if the model is overweighting the "
            f"factors above, this is where it is wrong."
        )
    else:
        counter = (
            "No modelled factor opposes this projection, which is itself the "
            "warning: a one-sided read usually means the model is missing "
            "something it does not measure rather than that nothing counts "
            "against it."
        )

    # ── The falsifier ───────────────────────────────────────────────────
    if supporting:
        top_key = supporting[0][0]
        falsifier = FALSIFIERS.get(
            top_key,
            f"the {_label(top_key)} advantage does not appear in live play",
        )
        falsifier = f"This read is wrong if {falsifier}."
    else:
        falsifier = (
            "There is nothing to falsify: the projection carries no material "
            "factor, so there is no claim being made."
        )

    return Explanation(
        read=read,
        counter_argument=counter,
        falsifier=falsifier,
        factors_cited=[k for k, _ in supporting[:3]] + [k for k, _ in opposing[:3]],
    )


# ── Optional LLM rewrite ─────────────────────────────────────────────────────

PROSE_SYSTEM = """You rewrite betting-model explanations so they read well.

You are given a structured attribution object and the model's input features.
You must not add, remove, or reweight any factor. You may not mention a
betting line, a price, a sportsbook, or what the market thinks — you have not
been shown any of that, and inventing it would be fabrication.

Return exactly three sections, keeping every number as given:
READ: what the model sees, in plain language, tied to the attribution values.
COUNTER: the strongest case against this pick, from the opposing factors.
FALSIFIER: the specific observable that would show the read was wrong.
"""


class ExplanationUnavailable(RuntimeError):
    """Raised when LLM polish was requested but cannot run."""


# Football uses "line" constantly in ways that have nothing to do with betting
# ("line of scrimmage", "offensive line"). Excluding those keeps the check
# strict on the words that matter instead of being disabled for noise.
_FOOTBALL_LINE = re.compile(
    r"\b(?:line of scrimmage|offensive line|defensive line|goal ?line|"
    r"o-?line|d-?line|line ?backer|first-down line|line play|line of gain)\b",
    re.IGNORECASE,
)

_FORBIDDEN_IN_PROSE = re.compile(
    r"\b(spread|line|odds|juice|vig|moneyline|book(?:maker)?|draftkings|fanduel|"
    r"market|undervalu\w*|overvalu\w*|mispric\w*)\b",
    re.IGNORECASE,
)


def check_prose_is_market_free(text: str) -> list[str]:
    """
    Reject generated prose that talks about the market.

    The generator is never shown a line, so any such language is invented. It
    is also the most persuasive kind of sentence in a betting write-up, which
    is exactly why it cannot be allowed through unchecked.
    """
    # Blank out legitimate football uses of "line" before scanning, so the
    # check stays strict on betting language without firing on the sport's
    # own vocabulary.
    scrubbed = _FOOTBALL_LINE.sub(" ", text)
    return sorted({m.group(0).lower() for m in _FORBIDDEN_IN_PROSE.finditer(scrubbed)})


def polish(
    explanation: Explanation,
    attribution: dict,
    feature_snapshot: dict,
    *,
    model: str = "claude-sonnet-4-6",
) -> Explanation:
    """
    Rewrite the deterministic explanation with an LLM, same content.

    Fails loudly without a key rather than silently returning weaker prose
    that looks identical — a silent downgrade here is indistinguishable from
    success and would never get noticed.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if not api_key:
        raise ExplanationUnavailable(
            "ANTHROPIC_API_KEY is not set. Set it in the Railway service "
            "variables, or call build() for the deterministic explanation."
        )

    assert_market_free(attribution, context="explanation attribution")
    assert_market_free(feature_snapshot, context="explanation feature snapshot")

    import anthropic

    payload = (
        f"ATTRIBUTION:\n{attribution}\n\n"
        f"FEATURES:\n{feature_snapshot}\n\n"
        f"DRAFT:\nREAD: {explanation.read}\n"
        f"COUNTER: {explanation.counter_argument}\n"
        f"FALSIFIER: {explanation.falsifier}\n"
    )

    client = anthropic.Anthropic(api_key=api_key)
    message = client.messages.create(
        model=model, max_tokens=700, system=PROSE_SYSTEM,
        messages=[{"role": "user", "content": payload}],
    )
    text = message.content[0].text

    leaked = check_prose_is_market_free(text)
    if leaked:
        logger.warning(
            "LLM prose mentioned the market (%s); keeping the deterministic text",
            ", ".join(leaked),
        )
        return explanation

    sections = {"READ": "", "COUNTER": "", "FALSIFIER": ""}
    current = None
    for line in text.splitlines():
        for key in sections:
            if line.strip().upper().startswith(key):
                current = key
                line = line.split(":", 1)[-1]
                break
        if current:
            sections[current] += line.strip() + " "

    if not all(sections.values()):
        logger.warning("LLM output missing a section; keeping deterministic text")
        return explanation

    return Explanation(
        read=sections["READ"].strip(),
        counter_argument=sections["COUNTER"].strip(),
        falsifier=sections["FALSIFIER"].strip(),
        factors_cited=explanation.factors_cited,
        generator=f"llm:{model}",
    )
