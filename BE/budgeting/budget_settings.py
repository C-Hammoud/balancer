"""
Per-user budget settings, kept with the user's preferences:

- commitments_in_budget: add each commitment installment due in a month to its category's budget
  (installments of commitments without a category go to a "Commitments" row).
- fixed_group_ids: parent categories whose spending is fixed (rent, a family transfer...). Their
  spending is left out of the daily spending rate, like commitment payments.
"""
from __future__ import annotations

from typing import Iterable

from .store import UserPreferencesFS


def _uid(user) -> str:
    return str(user.pk) if hasattr(user, "pk") else str(user)


def get_budget_settings(user) -> dict:
    prefs = UserPreferencesFS.get_for_user(_uid(user))
    if not prefs:
        return {"commitments_in_budget": False, "fixed_group_ids": []}
    return {
        "commitments_in_budget": bool(getattr(prefs, "commitments_in_budget", False)),
        "fixed_group_ids": [str(x) for x in (getattr(prefs, "fixed_group_ids", None) or [])],
    }


def save_budget_settings(
    user,
    *,
    commitments_in_budget: bool | None = None,
    fixed_group_ids: Iterable[str] | None = None,
) -> dict:
    """Save the given settings (None keeps the current value). Group ids must be visible to the user."""
    from .category_access import visible_groups

    uid = _uid(user)
    prefs = UserPreferencesFS.get_for_user(uid) or UserPreferencesFS(pk=uid, user_id=uid)
    if commitments_in_budget is not None:
        prefs.commitments_in_budget = bool(commitments_in_budget)
    if fixed_group_ids is not None:
        visible = {g.pk for g in visible_groups(user)}
        seen: list[str] = []
        for gid in fixed_group_ids:
            gid = str(gid or "").strip()
            if gid in visible and gid not in seen:
                seen.append(gid)
        prefs.fixed_group_ids = seen
    prefs.save()
    return get_budget_settings(user)
