"""Correlated-discounted orthogonal modality family log-odds fusion."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from pipeline.iw.features import FamilySignal, parse_utc, sigmoid

DEFAULT_FAMILY_SPECS: dict[str, tuple[bool, float]] = {
    # family_id: (epistemic_only, max_llr_cap)
    "F_narrative": (True, 2.6),
    "F_crowd": (True, 2.8),
    "F_airspace_phys": (False, 3.0),
    "F_maritime_phys": (False, 2.6),
    "F_rf_space_phys": (False, 2.4),
    "F_cyber_infra": (False, 2.8),
    "F_macro_ctx": (True, 0.8),
}


# v2.1: F_macro_ctx is context-only and MUST NOT count as an escalation family for L2/L3.
CONTEXT_ONLY_FAMILIES: frozenset[str] = frozenset({"F_macro_ctx"})


@dataclass(frozen=True, slots=True)
class FusedSnapshot:
    ts: datetime
    prior_logit: float
    total_llr: float
    posterior_prob: float
    family_llrs: dict[str, float]
    active_families: tuple[str, ...]
    escalation_families: tuple[str, ...]
    physical_families: tuple[str, ...]
    confirmation_llr: float


def fuse_signals_at(
    signals: list[FamilySignal],
    *,
    t_eval: datetime,
    window_hours: int = 36,
    prior_logit: float = -6.9078,
    family_specs: dict[str, tuple[bool, float]] | None = None,
    enabled_families: set[str] | None = None,
) -> FusedSnapshot:
    """Fuse active signals strictly in [t_eval - window_hours, t_eval] with family LLR caps."""
    te = parse_utc(t_eval)
    win_start = te - timedelta(hours=window_hours)
    specs = family_specs or DEFAULT_FAMILY_SPECS

    by_fam: dict[str, list[FamilySignal]] = defaultdict(list)
    conf_llr = 0.0
    for s in signals:
        if s.suppressed_reason is not None:
            continue
        if enabled_families is not None and s.family not in enabled_families:
            continue
        ts = parse_utc(s.ts)
        if win_start <= ts <= te:
            by_fam[s.family].append(s)
            if s.horizon_class == "confirmation":
                conf_llr += s.llr

    family_llrs: dict[str, float] = {}
    for fam, items in sorted(by_fam.items()):
        _, cap = specs.get(fam, (True, 2.0))
        # Within-family correlation discounting: take strongest signal + 0.15x remainder, capped!
        ordered = sorted((max(0.0, it.llr) for it in items), reverse=True)
        discounted = ordered[0] + 0.15 * sum(ordered[1:]) if ordered else 0.0
        # Allow confirmation shocks to reach up to 1.4x cap for L4 detection
        has_conf = any(it.horizon_class == "confirmation" for it in items)
        eff_cap = cap * (1.4 if has_conf else 1.0)
        family_llrs[fam] = round(min(discounted, eff_cap), 4)

    total_llr = round(sum(family_llrs.values()), 4)
    active_fams = tuple(sorted(k for k, v in family_llrs.items() if v > 0.0))
    esc_fams = tuple(sorted(k for k in active_fams if k not in CONTEXT_ONLY_FAMILIES))
    phys_fams = tuple(sorted(k for k in esc_fams if not specs.get(k, (True, 2.0))[0]))
    prob = round(sigmoid(prior_logit + total_llr), 6)
    return FusedSnapshot(
        ts=te,
        prior_logit=prior_logit,
        total_llr=total_llr,
        posterior_prob=prob,
        family_llrs=family_llrs,
        active_families=active_fams,
        escalation_families=esc_fams,
        physical_families=phys_fams,
        confirmation_llr=round(conf_llr, 4),
    )
