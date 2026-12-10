"""Guru Tension Free investment plan: a first lump sum, then equal SIP instalments.

Per instrument:   first investment = amount x first_pct / 100
                  remaining        = amount - first investment
                  SIP instalment   = remaining / sip_count
Across the strategy: total planned = amount x instruments.

Example (defaults): 30,000 each, 12 instruments, 20% first, 15 instalments ->
total 360,000; first 6,000; remaining 24,000; SIP 1,600.
"""
from typing import Dict


def tension_free_plan(amount: float, instruments: int = 12, first_pct: float = 20.0,
                      sip_count: int = 15) -> Dict[str, float]:
    amount      = max(float(amount or 0.0), 0.0)
    instruments = max(int(instruments or 1), 1)
    sip_count   = max(int(sip_count or 1), 1)
    first_pct   = min(max(float(first_pct or 0.0), 0.0), 100.0)

    first     = amount * first_pct / 100.0
    remaining = amount - first
    sip       = remaining / sip_count
    return {
        "amount":         amount,
        "instruments":    instruments,
        "first_pct":      first_pct,
        "sip_count":      sip_count,
        "total_planned":  amount * instruments,
        "first":          first,
        "remaining":      remaining,
        "sip":            sip,
        "first_total":    first * instruments,
        "remaining_total": remaining * instruments,
        "sip_total":      sip * instruments,      # all instruments, one instalment
    }
