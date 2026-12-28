"""Ordered L0 -> L4 escalation state machine with hysteresis and campaign locking."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from pipeline.iw.features import FamilySignal, parse_utc
from pipeline.iw.fusion_bayes import FusedSnapshot, fuse_signals_at

LEVEL_ORDER = {
    "L0_NORMAL": 0,
    "L1_WATCH": 1,
    "L2_ELEVATED": 2,
    "L3_HIGH": 3,
    "L4_UNCORROBORATED": 4,
    "L4_CONFIRMED": 5,
}


@dataclass(frozen=True, slots=True)
class StateTransition:
    ts: datetime
    theater: str
    from_level: str
    to_level: str
    horizon_class: str  # "precursor" | "confirmation" | "continuation" | "decay"
    campaign_locked: bool
    p_calibrated: float
    total_llr: float
    active_families: tuple[str, ...]
    physical_families: tuple[str, ...]
    family_llrs: dict[str, float]


@dataclass(frozen=True, slots=True)
class StateMachineConfig:
    tau_up_l1: float = 1.4
    tau_down_l1: float = 0.8
    tau_up_l2: float = 3.0
    tau_down_l2: float = 2.0
    tau_up_l3: float = 5.0
    tau_down_l3: float = 3.6
    l4_confirm_min_llr: float = 3.5
    l4_require_corroboration: bool = True
    l2_window_hours: int = 48
    l3_window_hours: int = 36
    l3_require_physical: bool = True
    campaign_lock_days: int = 30
    campaign_quiet_decay_hours: int = 72


def run_state_machine(
    theater: str,
    signals: list[FamilySignal],
    eval_times: list[datetime],
    *,
    cfg: StateMachineConfig | None = None,
    enabled_families: set[str] | None = None,
    prior_logit: float = -6.9078,
) -> tuple[list[StateTransition], list[FusedSnapshot]]:
    """Evaluate strictly causal L0->L4 escalation across sorted eval_times."""
    c = cfg or StateMachineConfig()
    times = sorted(parse_utc(t) for t in eval_times)
    cur_level = "L0_NORMAL"
    last_l4_ts: datetime | None = None
    last_active_ts: datetime | None = None

    transitions: list[StateTransition] = []
    snaps: list[FusedSnapshot] = []

    for te in times:
        snap = fuse_signals_at(
            signals,
            t_eval=te,
            window_hours=c.l3_window_hours,
            prior_logit=prior_logit,
            enabled_families=enabled_families,
        )
        snap_l2 = fuse_signals_at(
            signals,
            t_eval=te,
            window_hours=c.l2_window_hours,
            prior_logit=prior_logit,
            enabled_families=enabled_families,
        )
        snaps.append(snap)

        if snap.active_families:
            last_active_ts = te

        # Campaign lock decay check (30d max OR 72h quiet decay)
        in_campaign = False
        if last_l4_ts is not None:
            age = te - last_l4_ts
            quiet = (te - last_active_ts) if last_active_ts else age
            if age <= timedelta(days=c.campaign_lock_days) and quiet < timedelta(
                hours=c.campaign_quiet_decay_hours
            ):
                in_campaign = True
            elif quiet >= timedelta(hours=c.campaign_quiet_decay_hours):
                last_l4_ts = None

        cur_rank = LEVEL_ORDER[cur_level]
        target = cur_level
        horizon = "precursor"

        # v2.2 dual-channel L4 confirmation check:
        # (a) vertical Polymarket shock (F_crowd confirmation) self-corroborates, OR
        # (b) >= 2 independent escalation families (e.g. GDELT confirm + crowd/physical/cyber), OR
        # (c) physical/cyber confirmation hit. Single-channel GDELT caps at L4_UNCORROBORATED!
        win_l4 = te - timedelta(hours=c.l3_window_hours)
        conf_fams = {
            s.family
            for s in signals
            if s.suppressed_reason is None
            and s.horizon_class == "confirmation"
            and win_l4 <= parse_utc(s.ts) <= te
            and (enabled_families is None or s.family in enabled_families)
        }
        has_crowd_shock = "F_crowd" in conf_fams
        has_phys_conf = any(f not in ("F_narrative", "F_crowd", "F_macro_ctx") for f in conf_fams)
        is_corroborated = (
            (not c.l4_require_corroboration)
            or has_crowd_shock
            or has_phys_conf
            or len(snap.escalation_families) >= 2
        )

        # Upward transitions
        if snap.confirmation_llr >= c.l4_confirm_min_llr and is_corroborated:
            target = "L4_CONFIRMED"
            horizon = "continuation" if in_campaign else "confirmation"
            if not in_campaign:
                last_l4_ts = te
        elif snap.confirmation_llr >= c.l4_confirm_min_llr and not is_corroborated:
            if cur_rank < 4:
                target = "L4_UNCORROBORATED"
                horizon = "continuation" if in_campaign else "precursor"
        elif (
            len(snap.escalation_families) >= 3
            and (not c.l3_require_physical or len(snap.physical_families) >= 1)
            and snap.total_llr >= c.tau_up_l3
        ):
            if cur_rank < 3:
                target = "L3_HIGH"
                horizon = "continuation" if in_campaign else "precursor"
        elif len(snap_l2.escalation_families) >= 2 and snap_l2.total_llr >= c.tau_up_l2:
            if cur_rank < 2:
                target = "L2_ELEVATED"
                horizon = "continuation" if in_campaign else "precursor"
        elif len(snap_l2.escalation_families) >= 1 and snap_l2.total_llr >= c.tau_up_l1:
            if cur_rank < 1:
                target = "L1_WATCH"
                horizon = "continuation" if in_campaign else "precursor"
        else:
            # Hysteresis downward transitions (tau_down < tau_up)
            if cur_level in ("L4_CONFIRMED", "L4_UNCORROBORATED") and snap.confirmation_llr < 0.5:
                target = "L2_ELEVATED" if snap_l2.total_llr >= c.tau_down_l2 else "L0_NORMAL"
                horizon = "decay"
            elif cur_level == "L3_HIGH" and snap.total_llr < c.tau_down_l3:
                target = "L2_ELEVATED" if snap_l2.total_llr >= c.tau_down_l2 else "L1_WATCH"
                horizon = "decay"
            elif cur_level == "L2_ELEVATED" and snap_l2.total_llr < c.tau_down_l2:
                target = "L1_WATCH" if snap_l2.total_llr >= c.tau_down_l1 else "L0_NORMAL"
                horizon = "decay"
            elif cur_level == "L1_WATCH" and snap_l2.total_llr < c.tau_down_l1:
                target = "L0_NORMAL"
                horizon = "decay"

        if target != cur_level or (
            target == "L4_CONFIRMED"
            and horizon == "continuation"
            and in_campaign
            and snap.confirmation_llr >= c.l4_confirm_min_llr
            and (not transitions or transitions[-1].ts + timedelta(hours=12) <= te)
        ):
            transitions.append(
                StateTransition(
                    ts=te,
                    theater=theater,
                    from_level=cur_level,
                    to_level=target,
                    horizon_class=horizon,
                    campaign_locked=in_campaign,
                    p_calibrated=snap.posterior_prob,
                    total_llr=snap.total_llr,
                    active_families=snap.active_families,
                    physical_families=snap.physical_families,
                    family_llrs=dict(snap.family_llrs),
                )
            )
            cur_level = target

    return transitions, snaps
