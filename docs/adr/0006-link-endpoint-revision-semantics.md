# ADR-0006: Link Endpoint Revision Semantics (`pin-and-check`)

## Status
Accepted (2026-12-27)

## Context
In migration `0001_neton_core.sql`, `event_links` stores immutable foreign keys `src_event_id` and `dst_event_id` referencing specific revisions of `events`. However, `neton_event_links_at(T_v, T_k, aoi_id)` originally joined on `logical_key` rather than exact `id`. If an endpoint event `ev1` was superseded from `v1` (e.g., inside Gibraltar AOI, magnitude 4.1) to `v2` (e.g., relocated outside AOI or revised magnitude 2.8), a stale link scored against `ev1` `v1` could still surface as an active phantom link.

## Decision
Adopt **pin-and-check exact active revision match** in `0002_bitemporal_hardening.sql`:
1. `neton_event_links_at(p_tv, p_tk, p_aoi_id)` joins `latest_links` directly against `active_events` on **both** `ae_src.id = ll.src_event_id` and `ae_dst.id = ll.dst_event_id`.
2. Because `neton_events_at(p_tv, p_tk, p_aoi_id)` already returns only the latest non-retracted revision valid at `p_tv`, known by `p_tk`, and matching `p_aoi_id`, any link whose endpoint is retracted, superseded by a newer revision, shifted outside `p_tv`, or moved outside `p_aoi_id` is **immediately excluded** at that `T_k` (while remaining preserved and visible in earlier replays prior to `T_k`).
3. Downstream fusion jobs (Phase 2) must re-score and emit a new `event_links` revision pointing to the updated endpoint UUID when an event revision changes.

## Consequences
- Zero phantom arcs from stale event revisions.
- Slight conservative drop in visible links when an upstream feed revises a feature until the re-linking job completes — strictly preferable to displaying scientifically invalid arcs computed from obsolete coordinates or magnitudes.
