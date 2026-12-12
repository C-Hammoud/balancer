from calendar import month_name
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ParseError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from api.serializers import (
    BudgetForecastSerializer,
    BudgetThresholdSerializer,
    CategorySerializer,
    CommitmentSerializer,
    FinancialStandingSerializer,
    GroupSerializer,
    IncomeSourceSerializer,
    MarkPaymentSerializer,
    MerchantLinkSerializer,
    QuickTransactionSerializer,
    SavingsSerializer,
    ScheduleLineUpdateSerializer,
    TransactionSerializer,
    TypeCategoryMapSerializer,
)
from api.utils import decimal_to_json, transaction_to_dict, trigger_budget_alerts, user_id
from api.currency import convert_if_needed, resolve_report_currency
from budgeting import import_templates, report_export
from budgeting.alert_state import alert_is_snoozed, alert_state
from budgeting.budget_settings import get_budget_settings, save_budget_settings
from budgeting.category_access import (
    can_edit,
    get_visible_category,
    get_visible_group,
    visible_categories,
    visible_groups,
)
from budgeting.alerts import (
    SNOOZE_DAY_CHOICES,
    alert_counts,
    process_budget_alerts,
    refresh_alerts_for_user,
    reopen_alert,
    resolve_alert,
    snooze_alert,
    unsnooze_alert,
)
from budgeting.commitment_schedule import (
    ensure_schedule,
    evaluate_commitment_reminders,
    generate_schedule_lines,
    line_to_dict,
    mark_line_outstanding,
    mark_line_paid,
    record_line_payment,
    reverse_line_payment,
    schedule_progress,
    sync_payment_date,
)
from budgeting.store import (
    BudgetAlertFS,
    BudgetFS,
    BudgetThresholdFS,
    CategoryFS,
    CommitmentFS,
    CommitmentScheduleLineFS,
    FinancialStandingFS,
    GroupFS,
    IncomeSourceFS,
    MerchantCategoryLinkFS,
    SavingsFS,
    TransactionFS,
    TypeCategoryMapFS,
    CONSUMPTION_TYPES,
)
from budgeting.models import GoalStatus
from budgeting.plan_triggers import on_commitment_change
from budgeting.services import (
    actual_expense_total,
    spending_split,
    actual_income_total,
    apply_merchant_link_to_transactions,
    budget_utilization_report,
    categories_and_groups_for_user,
    effective_group_forecast,
    get_month_str,
    merchant_key_from_description,
    savings_figures,
    sub_forecast_sum,
    suggest_category_for_description,
    yearly_overview_report,
)


def _parse_account_id(data) -> str:
    if not isinstance(data, dict):
        return ""
    return (data.get("account_id") or data.get("income_source_id") or "").strip()


def _account_to_dict(s) -> dict:
    return {
        "id": s.pk,
        "name": s.name,
        "account_type": getattr(s, "account_type", "bank") or "bank",
        "order": s.order,
        "is_active": s.is_active,
        "is_default_for_expenses": bool(getattr(s, "is_default_for_expenses", False)),
    }


def _clear_expense_default_accounts(uid: str, except_pk: str | None = None) -> None:
    for acc in IncomeSourceFS.list_by_user(uid):
        if except_pk and acc.pk == except_pk:
            continue
        if getattr(acc, "is_default_for_expenses", False):
            acc.is_default_for_expenses = False
            acc.save()


def _query_int(request, name: str, default: int) -> int:
    """Integer query parameter; a malformed value is a 400, not a server error."""
    raw = request.query_params.get(name)
    if raw is None:
        return int(default)
    try:
        return int(str(raw).strip())
    except ValueError:
        raise ParseError(f"Invalid number: {raw}")


def _resolve_account(uid: str, account_id: str):
    if not account_id:
        return None, {"account_id": ["Select the account this transaction was done from."]}
    acc = IncomeSourceFS.get(account_id)
    if not acc or acc.user_id != uid:
        return None, {"account_id": ["Account not found."]}
    return acc, None


def _default_expense_account(uid: str):
    """The user's default account for expenses, else their first active account, else None."""
    accounts = [a for a in IncomeSourceFS.list_by_user(uid) if getattr(a, "is_active", True)]
    for a in accounts:
        if getattr(a, "is_default_for_expenses", False):
            return a
    accounts.sort(key=lambda a: (int(getattr(a, "order", 0) or 0), (a.name or "").lower()))
    return accounts[0] if accounts else None


def _payment_account(uid: str, data):
    """
    Account for a commitment payment: the one chosen, or the default expense account when none
    is chosen (None only when the user has no account yet). Returns (account, error).
    """
    account_id = _parse_account_id(data)
    if account_id:
        return _resolve_account(uid, account_id)
    return _default_expense_account(uid), None


COMMITMENT_CATEGORY_REQUIRED = "Choose the category this commitment's payments count in."


def _subcategory_named(user, group, name: str, fallback: str = "Commitment", created=None):
    """
    The subcategory called `name` under `group` (the user's own first), created when missing.
    A newly created one is appended to `created` when a list is given.
    """
    name = _merchant_name_from_description(name) or fallback
    in_group = [c for c in visible_categories(user) if c.group_id == group.pk]
    matches = [c for c in in_group if (c.name or "").strip().lower() == name.lower()]
    if matches:
        return next((c for c in matches if c.user_id), matches[0])
    c = CategoryFS(
        name=name,
        group_id=group.pk,
        include_in_reports=True,
        order=len(in_group),
        user_id=user_id(user),
    )
    c.save()
    if created is not None:
        created.append(c)
    return c


def _commitment_payment_category(user, commitment, data):
    """
    Merchant (subcategory) a commitment payment is saved under. Returns (subcategory, error).
      - "category_id" in the request: that merchant (optional).
      - otherwise the merchant named after the commitment under the category: "group_id" from the
        request, else the category saved on the commitment. Created when missing.
    A commitment without a saved category remembers the one used for its first payment.
    """
    data = data if isinstance(data, dict) else {}
    merchant_id = str(data.get("category_id") or "").strip()
    group_id = str(data.get("group_id") or "").strip()
    if merchant_id:
        sub = _require_subcategory(user, merchant_id)
        if not sub:
            return None, {"category_id": [_category_id_field_error(user, merchant_id)]}
    else:
        if group_id:
            group = get_visible_group(user, group_id)
            if not group:
                return None, {"group_id": ["Category not found."]}
        else:
            # The saved category may have been deleted since: then ask for one.
            group = get_visible_group(user, commitment.category_id) if commitment.category_id else None
            if not group:
                return None, {"group_id": [COMMITMENT_CATEGORY_REQUIRED]}
        sub = _subcategory_named(user, group, commitment.name)
    if not (commitment.category_id or "").strip() and sub.group_id:
        commitment.category_id = sub.group_id
        commitment.save()
    return sub, None


class BudgetSettingsView(APIView):
    """Budget settings: commitments in the budget, and fixed parent categories."""

    def get(self, request):
        return Response(get_budget_settings(request.user))

    def patch(self, request):
        data = request.data or {}
        errors = {}
        commitments_in_budget = None
        if "commitments_in_budget" in data:
            value = data.get("commitments_in_budget")
            if not isinstance(value, bool):
                errors["commitments_in_budget"] = ["Must be true or false."]
            commitments_in_budget = value
        fixed_group_ids = None
        if "fixed_group_ids" in data:
            value = data.get("fixed_group_ids")
            if not isinstance(value, list) or not all(isinstance(x, (str, int)) for x in value):
                errors["fixed_group_ids"] = ["Must be a list of category ids."]
            fixed_group_ids = [str(x) for x in value] if isinstance(value, list) else None
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)
        saved = save_budget_settings(
            request.user,
            commitments_in_budget=commitments_in_budget,
            fixed_group_ids=fixed_group_ids,
        )
        # Budgets changed shape: recompute this month's utilization alerts.
        today = date.today()
        refresh_alerts_for_user(request.user, today.year, today.month, force=True)
        return Response(saved)


class BudgetingDashboardView(APIView):
    def get(self, request):
        today = date.today()
        year = _query_int(request, "year", today.year)
        month = _query_int(request, "month", today.month)
        refresh_alerts_for_user(request.user, year, month, force=False)
        report_currency = resolve_report_currency(
            request.user, request.query_params.get("report_currency")
        )
        report = budget_utilization_report(
            request.user, year, month, report_currency=report_currency
        )
        pace = spending_split(
            request.user, year, month, report_currency=report_currency, report=report
        )
        open_alerts = [
            a for a in BudgetAlertFS.list_by_user(user_id(request.user), open_only=True, limit=200)
            if a.year == year and a.month == month and not alert_is_snoozed(a)
        ]
        return Response(decimal_to_json({
            "year": year,
            "month": month,
            "report_currency": report_currency,
            "report": report,
            "income_total": actual_income_total(
                request.user, year, month, report_currency=report_currency
            ),
            "expense_total": actual_expense_total(
                request.user, year, month, report_currency=report_currency
            ),
            "pace": pace,
            "budget_settings": get_budget_settings(request.user),
            "open_alerts": [
                {
                    "id": a.pk,
                    "severity": a.severity,
                    "title": a.title,
                    "description": a.description,
                    "alert_type": getattr(a, "alert_type", None) or "utilization",
                    "category_id": a.category_id,
                    "utilization_pct": a.utilization_pct,
                    "is_resolved": a.is_resolved,
                }
                for a in open_alerts
            ],
        }))


class YearlyOverviewView(APIView):
    """Year-level series for dashboard: each month's income, expense, util, remaining."""

    def get(self, request):
        today = date.today()
        year = _query_int(request, "year", today.year)
        report_currency = resolve_report_currency(
            request.user, request.query_params.get("report_currency")
        )
        payload = yearly_overview_report(
            request.user, year, report_currency=report_currency
        )
        for row in payload["months"]:
            m = row["month"]
            row["month_name"] = month_name[m]
            row["month_short"] = month_name[m][:3]
        return Response(decimal_to_json(payload))


class UtilizationReportView(APIView):
    def get(self, request):
        today = date.today()
        year = _query_int(request, "year", today.year)
        month = _query_int(request, "month", today.month)
        report_currency = resolve_report_currency(
            request.user, request.query_params.get("report_currency")
        )
        return Response(
            decimal_to_json(
                budget_utilization_report(
                    request.user, year, month, report_currency=report_currency
                )
            )
        )


class CategoryGroupListView(APIView):
    def get(self, request):
        groups_list, categories_by_id = categories_and_groups_for_user(request.user)
        return Response({
            "groups": [_group_dict(g, request.user) for g in groups_list],
            "categories": [
                _category_dict(c, getattr(c, "group_name", ""), request.user)
                for c in categories_by_id.values()
            ],
        })


def _ownership(obj, user) -> dict:
    """Shared defaults are read-only for normal users; their own items are editable."""
    return {
        "is_shared": not (getattr(obj, "user_id", "") or ""),
        "can_edit": can_edit(obj, user),
    }


def _group_dict(g: GroupFS, user=None):
    out = {"id": g.pk, "name": g.name, "order": g.order}
    if user is not None:
        out.update(_ownership(g, user))
    return out


def _category_dict(c: CategoryFS, group_name: str = "", user=None):
    out = {
        "id": c.pk,
        "name": c.name,
        "group_id": c.group_id,
        "group_name": group_name,
        "include_in_reports": c.include_in_reports,
        "order": c.order,
    }
    if user is not None:
        out.update(_ownership(c, user))
    return out


def _merchant_link_dict(link: MerchantCategoryLinkFS, categories_by_id, groups):
    """Serialize a merchant link with subcategory and parent group names."""
    cat = categories_by_id.get(link.category_id)
    group_id = ""
    group_name = ""
    category_name = ""
    if cat:
        category_name = cat.name
        group_id = cat.group_id or ""
        g = groups.get(group_id)
        group_name = g.name if g else getattr(cat, "group_name", "")
    return {
        "id": link.pk,
        "keyword": link.keyword,
        "category_id": link.category_id,
        "category_name": category_name,
        "group_id": group_id,
        "group_name": group_name,
    }


def _require_subcategory(user, category_id: str):
    """
    Merchant links and expense transactions use subcategories (CategoryFS), not parent groups.
    Returns the CategoryFS only if it exists and is visible to `user` (shared or their own).

    Category and group tables each have their own numeric ids (1, 2, 3…), so the same
    number can exist in both. Always resolve a subcategory id via CategoryFS first.
    """
    return get_visible_category(user, category_id)


def _category_id_field_error(user, category_id: str) -> str:
    """Human-readable validation message when category_id is not a usable subcategory."""
    g = get_visible_group(user, category_id)
    if g:
        subs = sorted(
            (c for c in visible_categories(user) if c.group_id == g.pk),
            key=lambda c: (c.order, c.name.lower()),
        )
        if subs:
            examples = ", ".join(c.name for c in subs[:6])
            return (
                f'"{g.name}" is a parent category, not a subcategory (merchant). '
                f'Pick one under it, e.g. {examples}.'
            )
        return (
            f'"{g.name}" is a parent category with no subcategories yet. '
            "Add merchants under Setup → Categories first."
        )
    return (
        f'Subcategory id "{category_id}" was not found. '
        "Choose a merchant (subcategory) under a parent category."
    )


def _wants_shared(request) -> bool:
    """Staff may create shared defaults by sending {"shared": true}."""
    flag = request.data.get("shared") in (True, "true", "1", 1)
    return flag and bool(getattr(request.user, "is_staff", False))


_READ_ONLY_SHARED = "Shared default categories can only be changed by an administrator."


class GroupListCreateView(APIView):
    """Parent categories (groups). Multiple subcategories belong to one parent."""

    def get(self, request):
        groups = sorted(visible_groups(request.user), key=lambda g: (g.order, g.name.lower()))
        return Response([_group_dict(g, request.user) for g in groups])

    def post(self, request):
        serializer = GroupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        name = cd["name"].strip()
        if not name:
            return Response({"name": ["Name is required."]}, status=status.HTTP_400_BAD_REQUEST)
        existing = [g for g in visible_groups(request.user) if g.name.lower() == name.lower()]
        if existing:
            return Response({"name": ["A category with this name already exists."]}, status=status.HTTP_400_BAD_REQUEST)
        owner = "" if _wants_shared(request) else user_id(request.user)
        g = GroupFS(name=name, order=cd.get("order", 0), user_id=owner)
        g.save()
        return Response(_group_dict(g, request.user), status=status.HTTP_201_CREATED)


class GroupDetailView(APIView):
    def patch(self, request, pk):
        g = get_visible_group(request.user, pk)
        if not g:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if not can_edit(g, request.user):
            return Response({"detail": _READ_ONLY_SHARED}, status=status.HTTP_403_FORBIDDEN)
        serializer = GroupSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        if "name" in cd:
            name = cd["name"].strip()
            if not name:
                return Response({"name": ["Name is required."]}, status=status.HTTP_400_BAD_REQUEST)
            clash = [x for x in visible_groups(request.user) if x.pk != pk and x.name.lower() == name.lower()]
            if clash:
                return Response({"name": ["A category with this name already exists."]}, status=status.HTTP_400_BAD_REQUEST)
            g.name = name
        if "order" in cd:
            g.order = cd["order"]
        g.save()
        return Response(_group_dict(g, request.user))

    def delete(self, request, pk):
        g = get_visible_group(request.user, pk)
        if not g:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if not can_edit(g, request.user):
            return Response({"detail": _READ_ONLY_SHARED}, status=status.HTTP_403_FORBIDDEN)
        # Any owner's subcategories block deletion (a shared group may hold users' subcategories).
        children = [c for c in CategoryFS.list_all(limit=5000) if c.group_id == pk]
        if children:
            return Response(
                {"detail": f"Remove or reassign {len(children)} subcategory(ies) before deleting this category."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        g.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CategoryListCreateView(APIView):
    """Subcategories under a parent category (group)."""

    def get(self, request):
        groups = {g.pk: g for g in visible_groups(request.user)}
        cats = sorted(visible_categories(request.user), key=lambda c: (c.order, c.name.lower()))
        group_id = (request.query_params.get("group_id") or "").strip()
        if group_id:
            cats = [c for c in cats if c.group_id == group_id]
        return Response([
            _category_dict(c, groups.get(c.group_id).name if c.group_id in groups else "", request.user)
            for c in cats
        ])

    def post(self, request):
        serializer = CategorySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        group = get_visible_group(request.user, cd["group_id"])
        if not group:
            return Response({"group_id": ["Parent category not found."]}, status=status.HTTP_400_BAD_REQUEST)
        name = cd["name"].strip()
        if not name:
            return Response({"name": ["Name is required."]}, status=status.HTTP_400_BAD_REQUEST)
        clash = [
            c for c in visible_categories(request.user)
            if c.group_id == group.pk and c.name.lower() == name.lower()
        ]
        if clash:
            return Response(
                {"name": ["A subcategory with this name already exists under this category."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Users may add their own subcategories under shared groups.
        shared = _wants_shared(request) and not (group.user_id or "")
        c = CategoryFS(
            name=name,
            group_id=group.pk,
            include_in_reports=cd.get("include_in_reports", True),
            order=cd.get("order", 0),
            user_id="" if shared else user_id(request.user),
        )
        c.save()
        return Response(_category_dict(c, group.name, request.user), status=status.HTTP_201_CREATED)


class CategoryDetailView(APIView):
    def patch(self, request, pk):
        c = get_visible_category(request.user, pk)
        if not c:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if not can_edit(c, request.user):
            return Response({"detail": _READ_ONLY_SHARED}, status=status.HTTP_403_FORBIDDEN)
        serializer = CategorySerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        if "group_id" in cd:
            group = get_visible_group(request.user, cd["group_id"])
            if not group:
                return Response({"group_id": ["Parent category not found."]}, status=status.HTTP_400_BAD_REQUEST)
            if not (c.user_id or "") and (group.user_id or ""):
                return Response(
                    {"group_id": ["A shared subcategory cannot move under a personal category."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            c.group_id = group.pk
        group = GroupFS.get(c.group_id)
        group_name = group.name if group else ""
        if "name" in cd:
            name = cd["name"].strip()
            if not name:
                return Response({"name": ["Name is required."]}, status=status.HTTP_400_BAD_REQUEST)
            clash = [
                x for x in visible_categories(request.user)
                if x.pk != pk and x.group_id == c.group_id and x.name.lower() == name.lower()
            ]
            if clash:
                return Response(
                    {"name": ["A subcategory with this name already exists under this category."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            c.name = name
        if "include_in_reports" in cd:
            c.include_in_reports = cd["include_in_reports"]
        if "order" in cd:
            c.order = cd["order"]
        c.save()
        return Response(_category_dict(c, group_name, request.user))

    def delete(self, request, pk):
        c = get_visible_category(request.user, pk)
        if not c:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if not can_edit(c, request.user):
            return Response({"detail": _READ_ONLY_SHARED}, status=status.HTTP_403_FORBIDDEN)
        # Clear type maps pointing at this subcategory
        for m in TypeCategoryMapFS.list_all(limit=5000):
            if m.category_id == pk:
                m.delete()
        c.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _budget_link_access_error(user, budget_id: str):
    if not budget_id:
        return None
    try:
        from budgeting.personal_budget_access import require_edit
        require_edit(user, budget_id)
    except PermissionError as exc:
        return str(exc) or "You do not have permission to modify this budget."
    return None


def _transaction_access(user, t):
    if not t:
        return None
    if t.user_id == user_id(user):
        return t
    bid = (getattr(t, "budget_id", None) or "").strip()
    if bid:
        try:
            from budgeting.personal_budget_access import require_edit
            require_edit(user, bid)
            return t
        except PermissionError:
            return None
    return None


class TransactionListCreateView(APIView):
    def get(self, request):
        month = request.query_params.get("month")
        txns = TransactionFS.list_by_user(user_id(request.user), month=month)
        return Response([transaction_to_dict(t) for t in txns])

    def post(self, request):
        serializer = TransactionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        direction = cd["direction"]
        category_id = cd.get("category_id") or None
        account_id = _parse_account_id(cd)
        commitment_id = (cd.get("commitment_id") or "").strip() or None
        schedule_line_id = (cd.get("schedule_line_id") or "").strip() or None
        include_in_utilization = bool(cd.get("include_in_utilization", False))
        budget_id = (cd.get("budget_id") or "").strip() or None
        budget_category_id = (cd.get("budget_category_id") or "").strip() or None
        if budget_id:
            err = _budget_link_access_error(request.user, budget_id)
            if err:
                return Response({"budget_id": [err]}, status=status.HTTP_403_FORBIDDEN)
        amount = cd["amount"]
        txn_date = cd["date"]
        description = cd["description"]
        note = (cd.get("note") or "").strip()
        txn_currency = cd.get("currency") or "USD"
        source_account = ""

        if commitment_id and direction != "income":
            # Commitment payment: the chosen account, else the default expense account.
            acc, acc_err = _payment_account(user_id(request.user), request.data)
        else:
            acc, acc_err = _resolve_account(user_id(request.user), account_id)
        if acc_err:
            return Response(acc_err, status=status.HTTP_400_BAD_REQUEST)
        source_account = acc.name if acc else ""
        income_source_id = acc.pk if acc else ""

        to_account_id = cd.get("to_account_id") or ""
        if to_account_id:
            dest, dest_err = _resolve_account(user_id(request.user), to_account_id)
            if dest_err:
                return Response({"to_account_id": dest_err["account_id"]}, status=status.HTTP_400_BAD_REQUEST)
            to_account_id = dest.pk

        paid_line = None
        if commitment_id:
            c = CommitmentFS.get(commitment_id)
            if not c or c.user_id != user_id(request.user):
                return Response({"commitment_id": ["Commitment not found."]}, status=status.HTTP_400_BAD_REQUEST)
            progress = schedule_progress(c)
            if schedule_line_id:
                paid_line = next(
                    (l for l in progress["lines"] if l.pk == schedule_line_id and l.status == "outstanding"),
                    None,
                )
            if not paid_line:
                outstanding = [l for l in progress["lines"] if l.status == "outstanding"]
                paid_line = outstanding[0] if outstanding else None
            if not paid_line:
                return Response(
                    {"commitment_id": ["No outstanding payment on this commitment."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            amount = paid_line.amount
            schedule_line_id = paid_line.pk
            direction = "expense"
            if not description or description.lower() == "unassigned":
                description = c.name
            if not note:
                note = f"Commitment payment — {c.name}"
            if paid_line.due_date and not request.data.get("date"):
                txn_date = paid_line.due_date
            txn_currency = getattr(c, "currency", None) or txn_currency or "USD"
            # Category (and optional merchant) the payment counts in; see _commitment_payment_category.
            sub, cat_err = _commitment_payment_category(request.user, c, request.data)
            if cat_err:
                return Response(cat_err, status=status.HTTP_400_BAD_REQUEST)
            category_id = sub.pk
            include_in_utilization = True

        if direction == "income":
            category_id = None
            commitment_id = None
            schedule_line_id = None
            if not (description or "").strip():
                return Response(
                    {"description": ["Enter what this income is (e.g. Salary)."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif direction == "transfer" and to_account_id:
            # Moving money between own accounts is not spending: no category.
            category_id = None
        else:
            if category_id:
                sub = _require_subcategory(request.user, category_id)
                if not sub:
                    return Response(
                        {"category_id": [_category_id_field_error(request.user, category_id)]},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                category_id = sub.pk
            if not commitment_id and not category_id and description:
                suggested = suggest_category_for_description(description, request.user)
                if suggested:
                    category_id = suggested.pk

        ext_id = ""
        if schedule_line_id:
            ext_id = f"commitment_line:{schedule_line_id}"
            if TransactionFS.exists_by_external_id(user_id(request.user), ext_id):
                return Response(
                    {"commitment_id": ["This installment was already recorded as a transaction."]},
                    status=status.HTTP_409_CONFLICT,
                )

        t = TransactionFS(
            user_id=user_id(request.user),
            date=txn_date,
            month=get_month_str(txn_date),
            description=description[:500],
            category_id=category_id,
            classification=None,
            amount=amount,
            currency=txn_currency,
            note=note,
            time=(cd.get("time") or datetime.now().strftime("%H:%M"))[:8],
            direction=direction,
            source_account=source_account,
            income_source_id=income_source_id or "",
            commitment_id=commitment_id or "",
            schedule_line_id=schedule_line_id or "",
            external_id=ext_id,
            include_in_utilization=include_in_utilization,
            budget_id=budget_id or "",
            budget_category_id=budget_category_id or "",
            to_account_id=to_account_id or "",
            status=cd.get("status") or "settled",
        )
        t.save()
        if paid_line:
            mark_line_paid(paid_line, txn_date)
        if direction != "transfer":
            trigger_budget_alerts(request.user, t.date.year if t.date else None, t.date.month if t.date else None)
        return Response(transaction_to_dict(t), status=status.HTTP_201_CREATED)


class TransactionDetailView(APIView):
    def _get(self, request, pk):
        t = TransactionFS.get(pk)
        return _transaction_access(request.user, t)

    def get(self, request, pk):
        t = self._get(request, pk)
        if not t:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(transaction_to_dict(t))

    def patch(self, request, pk):
        t = self._get(request, pk)
        if not t:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        for field in (
            "date",
            "time",
            "description",
            "category_id",
            "classification",
            "amount",
            "currency",
            "note",
            "direction",
            "source_account",
            "account_id",
            "income_source_id",
            "budget_id",
            "budget_category_id",
            "to_account_id",
            "status",
        ):
            if field not in request.data:
                continue
            val = request.data[field]
            if field in ("budget_id", "budget_category_id"):
                val = (val or "").strip()
                setattr(t, field, val)
                continue
            if field == "status":
                if val not in ("settled", "pending"):
                    return Response({"status": ['"%s" is not a valid choice.' % val]}, status=status.HTTP_400_BAD_REQUEST)
                t.status = val
                continue
            if field == "to_account_id":
                val = (val or "").strip()
                if val:
                    dest, dest_err = _resolve_account(user_id(request.user), val)
                    if dest_err:
                        return Response({"to_account_id": dest_err["account_id"]}, status=status.HTTP_400_BAD_REQUEST)
                    val = dest.pk
                t.to_account_id = val
                continue
            if field in ("account_id", "income_source_id"):
                val = (val or "").strip()
                if not val:
                    # Partial update: omit or empty means leave account unchanged.
                    continue
                acc, acc_err = _resolve_account(user_id(request.user), val)
                if acc_err:
                    return Response(acc_err, status=status.HTTP_400_BAD_REQUEST)
                t.income_source_id = acc.pk
                t.source_account = acc.name
                continue
            if field == "date" and isinstance(val, str):
                try:
                    val = date.fromisoformat(val[:10])
                except ValueError:
                    return Response(
                        {"date": ["Date has wrong format. Use one of these formats instead: YYYY-MM-DD."]},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            if field == "category_id" and val == "":
                val = None
            if field == "amount":
                try:
                    val = Decimal(str(val).strip())
                    if not val.is_finite():
                        raise InvalidOperation
                except InvalidOperation:
                    return Response({"amount": ["A valid number is required."]}, status=status.HTTP_400_BAD_REQUEST)
            if field == "time":
                val = (val or "")[:8]
            if field == "note":
                val = val or ""
            if field == "currency":
                val = val or "USD"
            setattr(t, field, val)
        if t.direction == "income":
            t.category_id = None
            if not (t.description or "").strip():
                return Response(
                    {"description": ["Enter what this income is (e.g. Salary)."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            # Validate only a newly chosen category: a shared-budget editor may keep
            # the owner's existing category without being able to see it.
            if t.category_id and "category_id" in request.data:
                sub = _require_subcategory(request.user, t.category_id)
                if not sub:
                    return Response(
                        {"category_id": [_category_id_field_error(request.user, t.category_id)]},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                t.category_id = sub.pk
        if t.direction != "transfer":
            t.to_account_id = ""
        elif t.to_account_id and t.to_account_id == t.income_source_id:
            return Response(
                {"to_account_id": ["Choose a different account to transfer to."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        elif t.to_account_id:
            # A one-row transfer moves money between own accounts: it is not spending.
            t.category_id = None
        if (t.budget_id or "").strip():
            err = _budget_link_access_error(request.user, t.budget_id)
            if err:
                return Response({"budget_id": [err]}, status=status.HTTP_403_FORBIDDEN)
        if t.date:
            t.month = get_month_str(t.date)
        t.save()
        trigger_budget_alerts(request.user, t.date.year if t.date else None, t.date.month if t.date else None)
        return Response(transaction_to_dict(t))

    def delete(self, request, pk):
        t = self._get(request, pk)
        if not t:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        year = t.date.year if t.date else None
        month = t.date.month if t.date else None
        line_id = (getattr(t, "schedule_line_id", "") or "").strip()
        t.delete()
        if line_id:
            # The installment is no longer paid once its payment is deleted.
            line = CommitmentScheduleLineFS.get(line_id)
            if line and line.status == "paid":
                mark_line_outstanding(line)
        trigger_budget_alerts(request.user, year, month)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---- Bulk actions: selected transactions and whole months ----

BULK_MAX_IDS = 1000
BULK_MAX_MONTHS = 240
BULK_UPDATE_FIELDS = ("status", "account_id", "category_id")


def _is_month_key(value) -> bool:
    """True for "YYYY-MM" with a real month."""
    if not isinstance(value, str) or len(value) != 7 or value[4] != "-":
        return False
    y, m = value[:4], value[5:]
    return y.isdigit() and m.isdigit() and 1 <= int(m) <= 12


def _row_month(t) -> str:
    return t.month or (get_month_str(t.date) if t.date else "")


def _keep_bank_text_in_note(description: str, merchant: str, note: str) -> str:
    """Same rule as the web app's preserveDescriptionInNote: keep the bank text once in the note."""
    desc = (description or "").strip()
    note = (note or "").strip()
    if not desc or desc == "Unassigned" or desc.lower() == (merchant or "").strip().lower():
        return note
    if not note:
        return desc
    return note if desc in note else f"{desc} · {note}"


def _delete_transaction_rows(user, rows) -> int:
    """Delete own transactions: reopen paid installments, then refresh alerts once per month."""
    months = set()
    for t in rows:
        line_id = (getattr(t, "schedule_line_id", "") or "").strip()
        if t.date:
            months.add((t.date.year, t.date.month))
        t.delete()
        if line_id:
            line = CommitmentScheduleLineFS.get(line_id)
            if line and line.status == "paid":
                mark_line_outstanding(line)
    for year, month in sorted(months):
        trigger_budget_alerts(user, year, month)
    return len(rows)


class TransactionMonthsView(APIView):
    """Every month that has transactions, newest first, with counts and totals per currency."""

    def get(self, request):
        summary: dict[str, dict] = {}
        for t in TransactionFS.list_all_for_user(user_id(request.user)):
            key = _row_month(t)
            if not key:
                continue
            row = summary.setdefault(
                key,
                {"month": key, "count": 0, "income_count": 0, "expense_count": 0, "transfer_count": 0,
                 "first_date": None, "last_date": None, "_totals": {}},
            )
            row["count"] += 1
            direction = t.direction if t.direction in ("income", "expense", "transfer") else "expense"
            row[direction + "_count"] += 1
            if t.date:
                d = t.date.isoformat()
                row["first_date"] = min(row["first_date"] or d, d)
                row["last_date"] = max(row["last_date"] or d, d)
            if direction != "transfer":
                cur = row["_totals"].setdefault(
                    t.currency or "USD", {"income": Decimal("0"), "expense": Decimal("0")}
                )
                cur[direction] += abs(Decimal(str(t.amount or 0)))
        out = []
        for key in sorted(summary, reverse=True):
            row = summary[key]
            totals = row.pop("_totals")
            row["totals"] = [
                {"currency": c, "income": str(v["income"].quantize(Decimal("0.01"))),
                 "expense": str(v["expense"].quantize(Decimal("0.01")))}
                for c, v in sorted(totals.items())
            ]
            out.append(row)
        return Response(out)


class TransactionMonthsDeleteView(APIView):
    """Delete every transaction in the chosen months: {"months": ["2026-01", ...]}."""

    def post(self, request):
        months = request.data.get("months") if isinstance(request.data, dict) else None
        if not isinstance(months, list) or not months:
            return Response({"months": ["Choose at least one month."]}, status=status.HTTP_400_BAD_REQUEST)
        if len(months) > BULK_MAX_MONTHS:
            return Response(
                {"months": [f"Choose at most {BULK_MAX_MONTHS} months at a time."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        bad = [m for m in months if not _is_month_key(m)]
        if bad:
            return Response(
                {"months": [f"Use the YYYY-MM format (got {bad[0]!r})."]}, status=status.HTTP_400_BAD_REQUEST
            )
        wanted = set(months)
        rows = [t for t in TransactionFS.list_all_for_user(user_id(request.user)) if _row_month(t) in wanted]
        deleted = _delete_transaction_rows(request.user, rows)
        return Response({"deleted": deleted, "months": sorted(wanted)})


class _BulkError(Exception):
    """A bulk request that cannot run; carries the 400/404 response to send back."""

    def __init__(self, body, code=status.HTTP_400_BAD_REQUEST):
        super().__init__(body)
        self.response = Response(body, status=code)


def _bulk_rows(uid: str, data: dict):
    """The user's own transactions named in data["ids"], and how many ids were not theirs."""
    ids = data.get("ids")
    if not isinstance(ids, list) or not ids:
        raise _BulkError({"ids": ["Select at least one transaction."]})
    if len(ids) > BULK_MAX_IDS:
        raise _BulkError({"ids": [f"Select at most {BULK_MAX_IDS} transactions at a time."]})
    wanted = {str(i) for i in ids}
    rows = [t for t in TransactionFS.list_all_for_user(uid) if t.pk in wanted]
    if not rows:
        raise _BulkError({"detail": "None of the selected transactions were found."}, status.HTTP_404_NOT_FOUND)
    return rows, len(wanted) - len(rows)


def _bulk_status_and_account(uid: str, changes: dict):
    """Validated (status, account) from a bulk "changes" object; either may be None."""
    new_status = changes.get("status")
    if "status" in changes and new_status not in ("settled", "pending"):
        raise _BulkError({"status": ['Use "settled" or "pending".']})
    acc = None
    if "account_id" in changes:
        acc, acc_err = _resolve_account(uid, str(changes.get("account_id") or "").strip())
        if acc_err:
            raise _BulkError(acc_err)
    return new_status, acc


def _apply_status_and_account(t, new_status, acc) -> bool:
    changed = False
    if new_status and t.status != new_status:
        t.status = new_status
        changed = True
    # A transfer cannot leave from the account it goes to.
    if acc and t.income_source_id != acc.pk and t.to_account_id != acc.pk:
        t.income_source_id = acc.pk
        t.source_account = acc.name
        changed = True
    return changed


def _apply_merchant(t, sub) -> bool:
    """Set an expense's merchant (subcategory), keeping the bank text once in the note."""
    if t.direction != "expense" or t.commitment_id or t.category_id == sub.pk:
        return False
    t.note = _keep_bank_text_in_note(t.description, sub.name, t.note)
    t.description = sub.name[:500]
    t.category_id = sub.pk
    return True


def _save_bulk_rows(user, changed_rows) -> None:
    """Save the changed rows, then refresh budget alerts once per month they touch."""
    months = set()
    for t in changed_rows:
        t.save()
        if t.date and t.direction != "transfer":
            months.add((t.date.year, t.date.month))
    for year, month in sorted(months):
        trigger_budget_alerts(user, year, month)


MERCHANT_NAME_MAX = 80


def _merchant_name_from_description(description: str) -> str:
    """Same rule as the web app's merchantNameFromDescription: one-line text, at most 80 chars."""
    return " ".join((description or "").split())[:MERCHANT_NAME_MAX].strip()


class TransactionBulkView(APIView):
    """
    Act on several of the user's own transactions at once.
      {"ids": [...], "action": "delete"}
      {"ids": [...], "action": "update", "changes": {"status", "account_id", "category_id"}}
    A merchant (category_id) only applies to expenses that are not commitment payments; other
    rows are counted as skipped. Ids that are not the user's are counted as missing.
    """

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        uid = user_id(request.user)
        try:
            if not isinstance(data.get("ids"), list) or not data.get("ids"):
                raise _BulkError({"ids": ["Select at least one transaction."]})
            action = data.get("action")
            if action not in ("delete", "update"):
                raise _BulkError({"action": ['Use "delete" or "update".']})
            rows, missing = _bulk_rows(uid, data)

            if action == "delete":
                return Response({"deleted": _delete_transaction_rows(request.user, rows), "missing": missing})

            changes = data.get("changes")
            if not isinstance(changes, dict) or not changes:
                raise _BulkError({"changes": ["Choose what to change."]})
            unknown = sorted(set(changes) - set(BULK_UPDATE_FIELDS))
            if unknown:
                raise _BulkError({"changes": [f"Cannot change {', '.join(unknown)} in bulk."]})
            new_status, acc = _bulk_status_and_account(uid, changes)
            sub = None
            if "category_id" in changes:
                cid = str(changes.get("category_id") or "").strip()
                sub = _require_subcategory(request.user, cid) if cid else None
                if not sub:
                    msg = _category_id_field_error(request.user, cid) if cid else "Pick a merchant (subcategory)."
                    raise _BulkError({"category_id": [msg]})
        except _BulkError as e:
            return e.response

        changed_rows = []
        for t in rows:
            changed = _apply_status_and_account(t, new_status, acc)
            if sub and _apply_merchant(t, sub):
                changed = True
            if changed:
                changed_rows.append(t)
        _save_bulk_rows(request.user, changed_rows)
        return Response({"updated": len(changed_rows), "skipped": len(rows) - len(changed_rows), "missing": missing})


class TransactionBulkCategorizeView(APIView):
    """
    Move the selected transactions under one parent category in a single call, each expense
    keeping its own merchant name:
      {"ids": [...], "group_id": "<parent category>", "changes": {"status"?, "account_id"?}}
    Every expense goes to the subcategory named after its description under that category; a
    name that does not exist there yet is created (owned by the user). Income, transfers and
    commitment payments keep their merchant but still get the optional status/account changes.
    Expenses with no description keep their merchant and are counted in "no_description".
    Returns {"updated", "skipped", "missing", "no_description", "created_categories": [...]}.
    """

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        uid = user_id(request.user)
        try:
            group = get_visible_group(request.user, str(data.get("group_id") or "").strip())
            if not group:
                raise _BulkError({"group_id": ["Parent category not found."]})
            changes = data.get("changes") or {}
            if not isinstance(changes, dict):
                raise _BulkError({"changes": ["Send the changes as an object."]})
            unknown = sorted(set(changes) - {"status", "account_id"})
            if unknown:
                raise _BulkError({"changes": [f"Cannot change {', '.join(unknown)} here."]})
            new_status, acc = _bulk_status_and_account(uid, changes)
            rows, missing = _bulk_rows(uid, data)
        except _BulkError as e:
            return e.response

        in_group = [c for c in visible_categories(request.user) if c.group_id == group.pk]
        by_name = {}
        for c in sorted(in_group, key=lambda c: (c.order, c.pk)):
            # The user's own subcategory wins over a shared one with the same name.
            key = c.name.strip().lower()
            if key not in by_name or (c.user_id and not by_name[key].user_id):
                by_name[key] = c
        created = []

        def subcategory_for(name: str):
            key = name.lower()
            if key not in by_name:
                c = CategoryFS(
                    name=name,
                    group_id=group.pk,
                    include_in_reports=True,
                    order=len(in_group) + len(created),
                    user_id=uid,
                )
                c.save()
                created.append(c)
                by_name[key] = c
            return by_name[key]

        changed_rows, no_description = [], 0
        for t in rows:
            changed = _apply_status_and_account(t, new_status, acc)
            if t.direction == "expense" and not t.commitment_id:
                name = _merchant_name_from_description(t.description)
                if not name or name == "Unassigned":
                    no_description += 1
                elif _apply_merchant(t, subcategory_for(name)):
                    changed = True
            if changed:
                changed_rows.append(t)
        _save_bulk_rows(request.user, changed_rows)
        return Response({
            "updated": len(changed_rows),
            "skipped": len(rows) - len(changed_rows),
            "missing": missing,
            "no_description": no_description,
            "created_categories": [_category_dict(c, group.name, request.user) for c in created],
        })


BULK_CREATE_MAX = 50


class TransactionBulkCreateView(APIView):
    """
    Quick add: create several expenses / incomes in one call.
      {"transactions": [{date, time?, direction?: "expense"|"income", description, amount,
                         currency?, account_id?, group_id?, category_id?, note?, status?}, ...]}
    - Account: the one given, else the default expense account.
    - Currency: the one given, else the user's default currency.
    - Expense: group_id (parent category) is required. category_id is one of its merchants; without
      it the merchant is the one named after the description (created under the category if new).
    All rows are checked first: any error returns 400 {"rows": {"<index>": {field: [msg]}}} and
    nothing is saved. Returns 201 {"created", "transactions", "created_categories"}.
    """

    def post(self, request):
        from api.user_preferences import get_user_preferences

        data = request.data if isinstance(request.data, dict) else {}
        items = data.get("transactions")
        if not isinstance(items, list) or not items:
            return Response({"transactions": ["Add at least one transaction."]}, status=status.HTTP_400_BAD_REQUEST)
        if len(items) > BULK_CREATE_MAX:
            return Response(
                {"transactions": [f"Add at most {BULK_CREATE_MAX} transactions at a time."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        uid = user_id(request.user)
        default_currency = get_user_preferences(request.user).get("default_currency") or "USD"
        default_account = None
        default_looked_up = False

        planned, errors = [], {}
        for index, item in enumerate(items):
            serializer = QuickTransactionSerializer(data=item if isinstance(item, dict) else {})
            if not serializer.is_valid():
                errors[str(index)] = serializer.errors
                continue
            cd = serializer.validated_data
            row_errors = {}
            if cd["account_id"]:
                acc, acc_err = _resolve_account(uid, cd["account_id"])
                if acc_err:
                    row_errors.update(acc_err)
            else:
                if not default_looked_up:
                    default_account, default_looked_up = _default_expense_account(uid), True
                acc = default_account
                if not acc:
                    row_errors["account_id"] = ["Add an account first (Setup → Accounts)."]
            group = sub = None
            if cd["direction"] == "expense":
                group = get_visible_group(request.user, cd["group_id"])
                if not group:
                    row_errors["group_id"] = ["Category not found."]
                elif cd["category_id"]:
                    sub = _require_subcategory(request.user, cd["category_id"])
                    if not sub:
                        row_errors["category_id"] = [_category_id_field_error(request.user, cd["category_id"])]
                    elif sub.group_id != group.pk:
                        row_errors["category_id"] = ["This merchant belongs to another category."]
                        sub = None
            if row_errors:
                errors[str(index)] = row_errors
            else:
                planned.append((cd, acc, group, sub))
        if errors:
            return Response({"rows": errors}, status=status.HTTP_400_BAD_REQUEST)

        created_categories, by_name, rows = [], {}, []
        for cd, acc, group, sub in planned:
            description = cd["description"]
            if cd["direction"] == "expense":
                if not sub:
                    key = (group.pk, _merchant_name_from_description(description).lower())
                    if key not in by_name:
                        by_name[key] = _subcategory_named(
                            request.user, group, description, fallback="Merchant", created=created_categories
                        )
                    sub = by_name[key]
                if not description:
                    description = sub.name
            txn_date = cd["date"]
            rows.append(TransactionFS(
                user_id=uid,
                date=txn_date,
                month=get_month_str(txn_date),
                description=description[:500],
                category_id=sub.pk if sub else None,
                classification=None,
                amount=cd["amount"],
                currency=cd["currency"] or default_currency,
                note=cd["note"],
                time=(cd["time"] or datetime.now().strftime("%H:%M"))[:8],
                direction=cd["direction"],
                source_account=acc.name if acc else "",
                income_source_id=acc.pk if acc else "",
                status=cd.get("status") or "settled",
            ))
        _save_bulk_rows(request.user, rows)
        group_names = {g.pk: g.name for g in visible_groups(request.user)}
        return Response(
            {
                "created": len(rows),
                "transactions": [transaction_to_dict(t) for t in rows],
                "created_categories": [
                    _category_dict(c, group_names.get(c.group_id, ""), request.user) for c in created_categories
                ],
            },
            status=status.HTTP_201_CREATED,
        )


class TransactionImportTemplateView(APIView):
    """
    A starting file for the import: GET .../transactions/import-template/<kind>/ with kind
    csv | csv-debit-credit | xlsx | json. Headers the importer recognises plus two example rows
    (one expense, one income), sent as a download.
    """

    def get(self, request, kind):
        try:
            content, content_type, filename = import_templates.build_template(kind, timezone.localdate())
        except import_templates.UnknownTemplate:
            return Response(
                {"detail": f"Unknown template. Use one of: {', '.join(import_templates.TEMPLATE_KINDS)}."},
                status=status.HTTP_404_NOT_FOUND,
            )
        response = HttpResponse(content, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store"
        return response


class ReportExportView(APIView):
    """
    Download a report: GET .../reports/export/?type=xlsx|pdf|csv|json&scope=year|month
    &year=&month=&transactions=1. Amounts in the main currency (or ?report_currency=); with
    transactions=1 the period's transactions are added (their own sheet in Excel).
    """

    def get(self, request):
        today = date.today()
        # "type", not "format": DRF reserves ?format= for its own renderers.
        fmt = (request.query_params.get("type") or "xlsx").strip().lower()
        scope = (request.query_params.get("scope") or "year").strip().lower()
        year = _query_int(request, "year", today.year)
        month = _query_int(request, "month", today.month)
        include = (request.query_params.get("transactions") or "").lower() in ("1", "true", "yes")
        currency = resolve_report_currency(request.user, request.query_params.get("report_currency"))
        try:
            content, content_type, filename = report_export.export_report(
                request.user, fmt, scope, year, month, currency, include
            )
        except report_export.ReportError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        response = HttpResponse(content, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store"
        return response


class TransactionUploadView(APIView):
    """
    Import a bank statement (.csv, .xlsx, .json or .pdf). Optional form fields:
      date_format: auto | dmy | mdy | ymd (auto: detect from the file, else the user's country)
      currency:    statement currency (default: the user's default currency)
      account_id:  account the statement belongs to
      password:    opens a password-protected PDF (used once, never stored). Without it such a
                   file returns 400 with code "password_required" (or "password_incorrect").
    Positive amounts are income and negative amounts are expenses (or use Debit/Credit columns).
    """

    parser_classes = [MultiPartParser]

    def post(self, request):
        from django.conf import settings as dj_settings

        from api.locale_defaults import VALID_CURRENCIES
        from api.user_preferences import get_user_preferences
        from budgeting import importer

        f = request.FILES.get("file")
        if not f:
            return Response(
                {"detail": "Choose a .csv, .xlsx, .json or .pdf file."}, status=status.HTTP_400_BAD_REQUEST
            )
        if f.size and f.size > dj_settings.TRANSACTION_IMPORT_MAX_BYTES:
            limit_mb = dj_settings.TRANSACTION_IMPORT_MAX_BYTES // (1024 * 1024)
            return Response({"detail": f"File is too large (max {limit_mb} MB)."}, status=status.HTTP_400_BAD_REQUEST)

        uid = user_id(request.user)
        prefs = get_user_preferences(request.user)

        currency = (request.data.get("currency") or prefs.get("default_currency") or "USD").strip().upper()
        if currency not in VALID_CURRENCIES:
            return Response({"currency": ["Unsupported currency."]}, status=status.HTTP_400_BAD_REQUEST)
        date_format = (request.data.get("date_format") or "auto").strip().lower()
        if date_format not in importer.DATE_FORMATS:
            return Response(
                {"date_format": ["Use one of: " + ", ".join(importer.DATE_FORMATS) + "."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        acc = None
        account_id = _parse_account_id(request.data)
        if account_id:
            acc, acc_err = _resolve_account(uid, account_id)
            if acc_err:
                return Response(acc_err, status=status.HTTP_400_BAD_REQUEST)

        try:
            rows, uncertain = importer.read_statement(f.name, f.read(), request.data.get("password") or "")
        except importer.StatementImportError as exc:
            body = {"detail": str(exc)}
            if getattr(exc, "code", None):
                body["code"] = exc.code
            return Response(body, status=status.HTTP_400_BAD_REQUEST)
        if len(rows) > dj_settings.TRANSACTION_IMPORT_MAX_ROWS + 1:
            return Response(
                {"detail": f"Too many rows (max {dj_settings.TRANSACTION_IMPORT_MAX_ROWS}). Split the file."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        col_map = importer.column_map(rows[0]) if rows else None
        data_rows = rows[1:] if col_map else rows
        if date_format == "auto":
            fallback = importer.default_date_format(prefs.get("country"))
            date_idx = col_map["date"] if col_map else 0
            date_format = importer.guess_date_format(
                (r[date_idx] for r in data_rows if len(r) > date_idx), fallback
            )

        created = skipped = matched = 0
        errors = []
        unmatched_map = {}
        months_touched: set[tuple[int, int]] = set()
        occurrences: dict[str, int] = {}

        for row_no, row in enumerate(data_rows, start=2 if col_map else 1):
            if not any((c or "").strip() for c in row):
                continue
            try:
                date_str, desc, amt_str = importer.extract_fields(row, col_map)
            except (IndexError, AttributeError, ValueError):
                skipped += 1
                errors.append({"row": row_no, "error": "Missing date, description or amount."})
                continue
            if date_str.lower() in importer.HEADER_ALIASES["date"]:
                continue
            try:
                txn_date = importer.parse_date(date_str, date_format)
                amount = importer.parse_amount(amt_str)
            except ValueError:
                skipped += 1
                errors.append({"row": row_no, "error": "Could not read date or amount: " + date_str + " / " + amt_str})
                continue
            direction = "income" if amount > 0 else "expense"
            amount = abs(amount)
            base = importer.dedupe_key(txn_date, amount, desc, 1)
            occurrences[base] = occurrences.get(base, 0) + 1
            ext_id = importer.dedupe_key(txn_date, amount, desc, occurrences[base])
            if TransactionFS.exists_by_external_id(uid, ext_id):
                skipped += 1
                continue

            cat = suggest_category_for_description(desc, request.user) if direction == "expense" else None

            t = TransactionFS(
                user_id=uid,
                date=txn_date,
                month=get_month_str(txn_date),
                description=desc[:500],
                amount=amount,
                currency=currency,
                direction=direction,
                category_id=cat.pk if cat else None,
                external_id=ext_id,
                source_account=acc.name if acc else "",
                income_source_id=acc.pk if acc else "",
            )
            t.save()
            created += 1
            months_touched.add((txn_date.year, txn_date.month))

            if direction == "expense":
                if cat:
                    matched += 1
                else:
                    merchant = merchant_key_from_description(desc)
                    key = merchant.lower()
                    if not key:
                        continue
                    bucket = unmatched_map.get(key)
                    if not bucket:
                        parts = [p for p in merchant.split() if not p.replace(".", "").isdigit()]
                        suggestion = " ".join(parts[:3]) if parts else merchant
                        bucket = {
                            "merchant": merchant,
                            "keyword_suggestion": suggestion[:80],
                            "count": 0,
                            "transaction_ids": [],
                            "sample_descriptions": [],
                        }
                        unmatched_map[key] = bucket
                    bucket["count"] += 1
                    bucket["transaction_ids"].append(t.pk)
                    if len(bucket["sample_descriptions"]) < 3 and desc not in bucket["sample_descriptions"]:
                        bucket["sample_descriptions"].append(desc[:120])

        alert_emails_sent = 0
        if created > 0:
            # Cover every month present in the file, then email new alerts immediately
            for y, m in sorted(months_touched):
                refresh_alerts_for_user(request.user, y, m, force=True)
            stats = process_budget_alerts(user=request.user)
            alert_emails_sent = stats.get("emails_sent", 0)
        unmatched = sorted(unmatched_map.values(), key=lambda x: (-x["count"], x["merchant"].lower()))
        return Response({
            "created": created,
            "skipped": skipped,
            "matched": matched,
            "unmatched_count": len(unmatched),
            "unmatched": unmatched,
            "alerts_emails_sent": alert_emails_sent,
            "date_format": date_format,
            "currency": currency,
            "errors": errors[:20],
            # PDF lines with no balance or CR/DR marker were imported as money out: worth a check.
            "uncertain_direction": uncertain,
        })


class BudgetListView(APIView):
    def get(self, request):
        today = date.today()
        year = _query_int(request, "year", today.year)
        month = _query_int(request, "month", today.month)
        from budgeting.services import actual_expense_by_category, budgets_in

        uid = user_id(request.user)
        # Budgets and spending in one currency: the main one unless ?report_currency= asks otherwise.
        report_currency = resolve_report_currency(
            request.user, request.query_params.get("report_currency")
        )
        groups_list, categories_by_id = categories_and_groups_for_user(request.user)
        groups_map = {g.pk: g for g in groups_list}
        budgets = budgets_in(
            request.user, BudgetFS.list_by_user(uid, year=year, month=month), report_currency
        )
        actuals = actual_expense_by_category(request.user, year, month, report_currency=report_currency)

        group_budgets = {
            b.group_id: b for b in budgets if (b.group_id or "").strip() and not (b.category_id or "").strip()
        }
        cat_budgets = {b.category_id: b for b in budgets if (b.category_id or "").strip()}

        rows = []
        for g in sorted(groups_list, key=lambda x: (x.order, x.name.lower())):
            subs = [
                c for c in categories_by_id.values()
                if c.group_id == g.pk and c.include_in_reports
            ]
            if not subs:
                continue
            group_actual = Decimal("0")
            sub_budgets = []
            for cat in sorted(subs, key=lambda c: (c.order, c.name.lower())):
                act = actuals.get(cat.pk) or Decimal("0")
                group_actual += act
                sb = cat_budgets.get(cat.pk)
                sub_budgets.append({
                    "category_id": cat.pk,
                    "category_name": cat.name,
                    "forecast": sb.forecast if sb else Decimal("0"),
                    "actual": act,
                })
            sub_sum = sub_forecast_sum(cat_budgets, subs)
            gb = group_budgets.get(g.pk)
            effective = effective_group_forecast(gb, sub_sum)
            explicit = (
                gb.forecast
                if gb and (gb.forecast or Decimal("0")) > Decimal("0")
                else None
            )
            if gb or sub_budgets or group_actual > 0 or sub_sum > 0:
                rows.append({
                    "group_id": g.pk,
                    "category_id": None,
                    "category_name": g.name,
                    "forecast": effective,
                    "forecast_explicit": explicit,
                    "forecast_from_subs": sub_sum,
                    "forecast_is_derived": explicit is None and sub_sum > Decimal("0"),
                    "actual": group_actual,
                    "sub_budgets": sub_budgets,
                })
        return Response(decimal_to_json({
            "year": year, "month": month, "report_currency": report_currency, "rows": rows,
        }))


class BudgetGroupDetailView(APIView):
    """Monthly forecast for a parent category (group); subcategory budgets are optional."""

    def patch(self, request, year, month, group_id):
        uid = user_id(request.user)
        group = get_visible_group(request.user, group_id)
        if not group:
            return Response({"detail": "Category not found."}, status=status.HTTP_404_NOT_FOUND)
        b = BudgetFS.get_by_user_group_month(uid, str(group_id), int(year), int(month))
        if not b:
            b = BudgetFS(
                user_id=uid,
                group_id=str(group_id),
                category_id="",
                year=int(year),
                month=int(month),
                forecast=Decimal("0"),
            )
        serializer = BudgetForecastSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        b.forecast = serializer.validated_data["forecast"]
        b.currency = resolve_report_currency(request.user)
        b.save()
        trigger_budget_alerts(request.user, int(year), int(month))
        return Response(
            decimal_to_json({
                "forecast": b.forecast,
                "group_id": group_id,
                "year": year,
                "month": month,
            })
        )


class BudgetDetailView(APIView):
    def get(self, request, year, month, category_id):
        uid = user_id(request.user)
        b = BudgetFS.get_by_user_category_month(uid, str(category_id), int(year), int(month))
        if not b:
            b = BudgetFS(
                user_id=uid,
                category_id=str(category_id),
                group_id="",
                year=int(year),
                month=int(month),
                forecast=Decimal("0"),
                currency=resolve_report_currency(request.user),
            )
            b.save()
        from budgeting.services import budgets_in

        shown = budgets_in(request.user, [b])[0]
        return Response(
            decimal_to_json({
                "forecast": shown.forecast,
                "currency": resolve_report_currency(request.user),
                "category_id": category_id,
                "year": year,
                "month": month,
            })
        )

    def patch(self, request, year, month, category_id):
        uid = user_id(request.user)
        if not get_visible_category(request.user, str(category_id)):
            return Response({"detail": "Category not found."}, status=status.HTTP_404_NOT_FOUND)
        b = BudgetFS.get_by_user_category_month(uid, str(category_id), int(year), int(month))
        if not b:
            b = BudgetFS(
                user_id=uid,
                category_id=str(category_id),
                group_id="",
                year=int(year),
                month=int(month),
                forecast=Decimal("0"),
            )
        serializer = BudgetForecastSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        b.forecast = serializer.validated_data["forecast"]
        b.currency = resolve_report_currency(request.user)
        b.save()
        trigger_budget_alerts(request.user, int(year), int(month))
        return Response(decimal_to_json({"forecast": b.forecast}))


def _savings_dict(request, s) -> dict:
    """
    One savings month. Target and actual are in the month's own currency, so they can be compared;
    ?report_currency= converts both to another currency for display.
    """
    target, actual, currency = savings_figures(request.user, s)
    shown = currency
    wanted = (request.query_params.get("report_currency") or "").strip().upper()
    if wanted and wanted != currency:
        shown = resolve_report_currency(request.user, wanted)
        target = convert_if_needed(target, currency, shown)
        actual = convert_if_needed(actual, currency, shown)
    progress = (actual / target * 100).quantize(Decimal("1")) if target and target > 0 else None
    return decimal_to_json({
        "year": s.year,
        "month": s.month,
        "currency": currency,
        "report_currency": shown,
        "target": target,
        "actual": actual,
        "actual_is_manual": s.actual is not None,
        "progress_pct": progress,
        "goal_status": s.goal_status,
        "goal_status_display": dict(GoalStatus.choices).get(s.goal_status, s.goal_status),
    })


class SavingsListView(APIView):
    def get(self, request):
        rows = SavingsFS.list_by_user(user_id(request.user))
        return Response([_savings_dict(request, s) for s in rows])


class SavingsDetailView(APIView):
    def get(self, request, year, month):
        obj = SavingsFS.get_by_user_month(user_id(request.user), int(year), int(month))
        if not obj:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(_savings_dict(request, obj))

    def patch(self, request, year, month):
        uid = user_id(request.user)
        obj = SavingsFS.get_by_user_month(uid, int(year), int(month))
        if not obj:
            obj = SavingsFS(user_id=uid, year=int(year), month=int(month), target=Decimal("0"), goal_status="pending")
        serializer = SavingsSerializer(data={**request.data, "year": year, "month": month})
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        obj.target = cd["target"]
        obj.actual = cd.get("actual")
        # Target and a manual actual are entered in this currency; the derived actual is calculated in it.
        obj.currency = cd.get("currency") or obj.currency or resolve_report_currency(request.user)
        obj.goal_status = cd["goal_status"]
        obj.save()
        return Response(_savings_dict(request, obj))


def _commitment_group_id(user, value):
    """Validated parent category id for a commitment ("" clears it). Returns (id, error)."""
    gid = str(value or "").strip()
    if not gid:
        return "", None
    group = get_visible_group(user, gid)
    if not group:
        return "", {"category_id": ["Category not found."]}
    return group.pk, None


def _commitment_category_fields(user, c, group_names: dict | None = None) -> dict:
    """category_id / category_name of a commitment for the API ("" when none or deleted)."""
    gid = (getattr(c, "category_id", "") or "").strip()
    if not gid:
        return {"category_id": "", "category_name": ""}
    if group_names is not None:
        name = group_names.get(gid, "")
    else:
        group = get_visible_group(user, gid)
        name = group.name if group else ""
    return {"category_id": gid if name else "", "category_name": name}


def _commitment_price_fields(c) -> dict:
    """Total amount (price), down payment and its date of a commitment for the API."""
    dp_date = getattr(c, "down_payment_date", None)
    return {
        "total_amount": getattr(c, "total_amount", None) or Decimal("0"),
        "down_payment": getattr(c, "down_payment", None) or Decimal("0"),
        "down_payment_date": dp_date.isoformat() if dp_date else None,
    }


class CommitmentListCreateView(APIView):
    def get(self, request):
        uid = user_id(request.user)
        # Opportunistically send due reminders while the user is active
        try:
            evaluate_commitment_reminders(request.user)
        except Exception:
            pass
        items = CommitmentFS.list_by_user(uid)
        group_names = {g.pk: g.name for g in visible_groups(request.user)}
        seen_ids = set()
        out = []
        for c in items:
            if not c.pk or c.pk in seen_ids:
                continue
            seen_ids.add(c.pk)
            progress = schedule_progress(c)
            out.append(decimal_to_json({
                "id": c.pk,
                "name": c.name,
                "amount": c.amount,
                "start_date": c.start_date.isoformat() if c.start_date else None,
                "term_months": c.term_months,
                "frequency": c.frequency,
                "payment_amount": c.payment_amount,
                "balloon": c.balloon,
                **_commitment_price_fields(c),
                "currency": getattr(c, "currency", None) or "USD",
                **_commitment_category_fields(request.user, c, group_names),
                "reminder_enabled": c.reminder_enabled,
                "reminder_days_before": c.reminder_days_before,
                "remaining_principal": progress["remaining_principal"],
                "payments_total": progress["payments_total"],
                "payments_completed": progress["payments_completed"],
                "payments_remaining": progress["payments_remaining"],
                "next_due_date": progress["next_due_date"],
                "next_due_amount": progress["next_due_amount"],
                "next_due_line_id": progress.get("next_due_line_id"),
                "upcoming_count": progress["upcoming_count"],
                "overdue_count": progress["overdue_count"],
            }))
        return Response(out)

    def post(self, request):
        serializer = CommitmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        category_id, cat_err = _commitment_group_id(request.user, cd.get("category_id"))
        if cat_err:
            return Response(cat_err, status=status.HTTP_400_BAD_REQUEST)
        total_amount = cd.get("total_amount") or Decimal("0")
        down_payment = cd.get("down_payment")
        if down_payment is None:
            down_payment = max(total_amount - cd["amount"], Decimal("0")) if total_amount > 0 else Decimal("0")
        c = CommitmentFS(
            user_id=user_id(request.user),
            name=cd["name"],
            amount=cd["amount"],
            start_date=cd["start_date"],
            term_months=cd["term_months"],
            frequency=cd["frequency"],
            payment_amount=cd["payment_amount"],
            balloon=cd.get("balloon") or Decimal("0"),
            total_amount=total_amount,
            down_payment=down_payment,
            down_payment_date=cd.get("down_payment_date"),
            currency=cd.get("currency") or "USD",
            category_id=category_id,
            reminder_enabled=cd.get("reminder_enabled", True),
            reminder_days_before=cd.get("reminder_days_before", 3),
        )
        c.save()
        generate_schedule_lines(c, replace=True)
        on_commitment_change(request.user, c.pk, "created", c.name)
        return Response({"id": c.pk}, status=status.HTTP_201_CREATED)


class CommitmentDetailView(APIView):
    def get(self, request, pk):
        c = CommitmentFS.get(pk)
        if not c or c.user_id != user_id(request.user):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        progress = schedule_progress(c)
        lines = progress["lines"]
        # One row per installment in API response
        seen_line_ids = set()
        unique_lines = []
        for l in lines:
            if l.pk and l.pk in seen_line_ids:
                continue
            if l.pk:
                seen_line_ids.add(l.pk)
            unique_lines.append(l)
        return Response(decimal_to_json({
            "id": c.pk,
            "name": c.name,
            "amount": c.amount,
            "start_date": c.start_date.isoformat() if c.start_date else None,
            "term_months": c.term_months,
            "frequency": c.frequency,
            "payment_amount": c.payment_amount,
            "balloon": c.balloon,
            **_commitment_price_fields(c),
            "currency": getattr(c, "currency", None) or "USD",
            **_commitment_category_fields(request.user, c),
            "reminder_enabled": c.reminder_enabled,
            "reminder_days_before": c.reminder_days_before,
            "remaining_principal": progress["remaining_principal"],
            "payments_total": progress["payments_total"],
            "payments_completed": progress["payments_completed"],
            "payments_remaining": progress["payments_remaining"],
            "next_due_date": progress["next_due_date"],
            "next_due_amount": progress["next_due_amount"],
            "upcoming_count": progress["upcoming_count"],
            "overdue_count": progress["overdue_count"],
            "down_payment_paid": progress["down_payment_paid"],
            "schedule": [line_to_dict(l) for l in unique_lines],
        }))

    def patch(self, request, pk):
        c = CommitmentFS.get(pk)
        if not c or c.user_id != user_id(request.user):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = CommitmentSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        cd = dict(serializer.validated_data)
        if "category_id" in request.data:
            cd["category_id"], cat_err = _commitment_group_id(request.user, request.data.get("category_id"))
            if cat_err:
                return Response(cat_err, status=status.HTTP_400_BAD_REQUEST)
        else:
            cd.pop("category_id", None)
        schedule_fields = {
            "start_date", "term_months", "frequency", "payment_amount", "balloon",
            "down_payment", "down_payment_date",
        }
        touched_schedule = False
        for field, value in cd.items():
            setattr(c, field, value)
            if field in schedule_fields:
                touched_schedule = True
        c.save()
        # Rebuild outstanding installments; paid ones (and their transactions) are kept.
        if touched_schedule:
            generate_schedule_lines(c, replace=True)
            on_commitment_change(request.user, c.pk, "updated", c.name)
        return Response({"id": c.pk})

    def delete(self, request, pk):
        c = CommitmentFS.get(pk)
        if not c or c.user_id != user_id(request.user):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        CommitmentScheduleLineFS.delete_by_commitment(c.pk)
        c.delete()
        on_commitment_change(request.user, c.pk, "deleted", c.name)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CommitmentScheduleView(APIView):
    def get(self, request, pk):
        c = CommitmentFS.get(pk)
        if not c or c.user_id != user_id(request.user):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        lines = ensure_schedule(c)
        return Response(decimal_to_json([line_to_dict(l) for l in lines]))


class CommitmentSchedulePayView(APIView):
    def post(self, request, pk, line_id):
        c = CommitmentFS.get(pk)
        if not c or c.user_id != user_id(request.user):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        line = CommitmentScheduleLineFS.get(line_id)
        if not line or line.commitment_id != c.pk:
            return Response({"detail": "Schedule line not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = MarkPaymentSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        paid_date = serializer.validated_data.get("paid_date") or date.today()
        uid = user_id(request.user)

        # Category from the request or the commitment (merchant optional); the chosen account,
        # else the default expense account.
        sub, cat_err = _commitment_payment_category(request.user, c, request.data)
        if cat_err:
            return Response(cat_err, status=status.HTTP_400_BAD_REQUEST)
        acc, acc_err = _payment_account(uid, request.data)
        if acc_err:
            return Response(acc_err, status=status.HTTP_400_BAD_REQUEST)

        # Marking paid always records the expense, so savings stay correct.
        _, txn = record_line_payment(
            request.user, c, line, paid_date, category_id=sub.pk, account=acc
        )
        trigger_budget_alerts(request.user, paid_date.year, paid_date.month)
        out = line_to_dict(line)
        out["transaction_id"] = txn.pk
        return Response(decimal_to_json(out))


class CommitmentScheduleLineDetailView(APIView):
    """Update due_date / payment_date / amount on a schedule installment."""

    def patch(self, request, pk, line_id):
        c = CommitmentFS.get(pk)
        if not c or c.user_id != user_id(request.user):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        line = CommitmentScheduleLineFS.get(line_id)
        if not line or line.commitment_id != c.pk:
            return Response({"detail": "Schedule line not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = ScheduleLineUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        was_paid = line.status == "paid"
        if "due_date" in cd:
            line.due_date = cd["due_date"]
            line.reminder_sent = False
        if "amount" in cd:
            line.amount = cd["amount"]

        target_status = line.status
        target_paid_date = line.paid_date
        if "status" in cd:
            target_status = cd["status"]
            if target_status == "outstanding":
                target_paid_date = None
        if "paid_date" in cd:
            target_paid_date = cd["paid_date"]
            target_status = "paid" if cd["paid_date"] else (
                "outstanding" if target_status == "paid" else target_status
            )

        # Paid <-> outstanding goes through the same flow as pay/unpay (records or
        # removes the expense transaction); other edits keep the transaction in step.
        if target_status == "paid" and not was_paid:
            record_line_payment(request.user, c, line, target_paid_date or date.today())
        elif target_status != "paid" and was_paid:
            reverse_line_payment(request.user, line)
            if line.status != target_status:
                line.status = target_status
                line.save()
        else:
            line.status = target_status
            line.paid_date = target_paid_date
            line.save()
            if line.status == "paid":
                sync_payment_date(request.user, line)
        return Response(decimal_to_json(line_to_dict(line)))


class CommitmentScheduleUnpayView(APIView):
    def post(self, request, pk, line_id):
        c = CommitmentFS.get(pk)
        if not c or c.user_id != user_id(request.user):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        line = CommitmentScheduleLineFS.get(line_id)
        if not line or line.commitment_id != c.pk:
            return Response({"detail": "Schedule line not found."}, status=status.HTTP_404_NOT_FOUND)
        # Removes the linked expense transaction too.
        reverse_line_payment(request.user, line)
        trigger_budget_alerts(request.user)
        return Response(decimal_to_json(line_to_dict(line)))


class CommitmentRegenerateScheduleView(APIView):
    def post(self, request, pk):
        c = CommitmentFS.get(pk)
        if not c or c.user_id != user_id(request.user):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        lines = generate_schedule_lines(c, replace=True)
        on_commitment_change(request.user, c.pk, "updated", c.name)
        return Response(decimal_to_json({
            "id": c.pk,
            "payments_total": len(lines),
            "schedule": [line_to_dict(l) for l in lines],
        }))


class FinancialStandingListCreateView(APIView):
    def get(self, request):
        from budgeting.services import standings_in

        uid = user_id(request.user)
        # Each snapshot is converted from the currency it was entered in to the main currency.
        currency = resolve_report_currency(request.user, request.query_params.get("report_currency"))
        items = standings_in(request.user, FinancialStandingFS.list_by_user(uid), currency)
        return Response([
            decimal_to_json({
                "id": s.pk,
                "currency": currency,
                "snapshot_date": s.snapshot_date.isoformat() if s.snapshot_date else None,
                "total_assets": s.total_assets,
                "current_assets": s.current_assets,
                "fixed_assets": s.fixed_assets,
                "total_liabilities": s.total_liabilities,
                "short_term_liabilities": s.short_term_liabilities,
                "long_term_liabilities": s.long_term_liabilities,
                "notes": s.notes,
            })
            for s in items
        ])

    def post(self, request):
        serializer = FinancialStandingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        s = FinancialStandingFS(
            user_id=user_id(request.user),
            snapshot_date=cd["snapshot_date"],
            total_assets=cd.get("total_assets") or Decimal("0"),
            current_assets=cd.get("current_assets") or Decimal("0"),
            fixed_assets=cd.get("fixed_assets") or Decimal("0"),
            total_liabilities=cd.get("total_liabilities") or Decimal("0"),
            short_term_liabilities=cd.get("short_term_liabilities") or Decimal("0"),
            long_term_liabilities=cd.get("long_term_liabilities") or Decimal("0"),
            currency=resolve_report_currency(request.user),
            notes=cd.get("notes") or "",
        )
        s.save()
        return Response({"id": s.pk}, status=status.HTTP_201_CREATED)


class AlertListView(APIView):
    def get(self, request):
        uid = user_id(request.user)
        show = request.query_params.get("show", "open")
        today = date.today()
        year = _query_int(request, "year", today.year)
        month = _query_int(request, "month", today.month)
        refresh = request.query_params.get("refresh", "").lower() in ("1", "true", "yes")
        if refresh:
            refresh_alerts_for_user(request.user, year, month, force=True)
        alerts = BudgetAlertFS.list_by_user(uid, open_only=False, limit=300)
        if show != "all":
            # open = unresolved and not snoozed; snoozed; resolved
            wanted = show if show in ("snoozed", "resolved") else "open"
            alerts = [a for a in alerts if alert_state(a) == wanted]
        return Response([_alert_dict(a) for a in alerts])


def _iso(value):
    return value.isoformat() if value else None


def _alert_dict(a) -> dict:
    return decimal_to_json({
        "id": a.pk,
        "severity": a.severity,
        "title": a.title,
        "description": a.description,
        "alert_type": getattr(a, "alert_type", None) or "utilization",
        "year": a.year,
        "month": a.month,
        "category_id": a.category_id,
        "utilization_pct": a.utilization_pct,
        "actual": a.actual,
        "forecast": a.forecast,
        "is_resolved": a.is_resolved,
        "state": alert_state(a),
        "resolution": getattr(a, "resolution", "") or "",
        "resolved_at": _iso(getattr(a, "resolved_at", None)),
        "snoozed_until": _iso(getattr(a, "snoozed_until", None)) if alert_is_snoozed(a) else None,
        "created_at": _iso(getattr(a, "created_at", None)),
        "commitment_id": getattr(a, "commitment_id", "") or "",
        "schedule_line_id": getattr(a, "schedule_line_id", "") or "",
        "due_date": getattr(a, "due_date", "") or "",
        "commitment_name": getattr(a, "commitment_name", "") or "",
    })


def _snooze_days(data):
    try:
        days = int(data.get("days", 1))
    except (TypeError, ValueError):
        return None
    return days if days in SNOOZE_DAY_CHOICES else None


class AlertResolveView(APIView):
    def post(self, request, pk):
        alert = resolve_alert(request.user, pk)
        if not alert:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response({"id": alert.pk, "is_resolved": True})


class AlertReopenView(APIView):
    def post(self, request, pk):
        alert = reopen_alert(request.user, pk)
        if not alert:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(_alert_dict(alert))


class AlertSnoozeView(APIView):
    """POST {"days": 1|3|7} to snooze; DELETE to unsnooze."""

    def post(self, request, pk):
        days = _snooze_days(request.data)
        if days is None:
            return Response(
                {"days": [f"Choose one of {', '.join(map(str, SNOOZE_DAY_CHOICES))} days."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        alert = snooze_alert(request.user, pk, days)
        if not alert:
            return Response({"detail": "Not found or already resolved."}, status=status.HTTP_404_NOT_FOUND)
        return Response(_alert_dict(alert))

    def delete(self, request, pk):
        alert = unsnooze_alert(request.user, pk)
        if not alert:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(_alert_dict(alert))


class AlertBulkView(APIView):
    """
    POST {"action": "resolve"|"reopen"|"snooze"|"unsnooze", "ids": [...], "days": 1|3|7}
    Applies to the caller's own alerts only; unknown ids are reported, not fatal.
    """

    MAX_IDS = 300

    def post(self, request):
        action = (request.data.get("action") or "").strip()
        ids = request.data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return Response({"ids": ["Select at least one alert."]}, status=status.HTTP_400_BAD_REQUEST)
        if len(ids) > self.MAX_IDS:
            return Response({"ids": [f"At most {self.MAX_IDS} alerts at once."]}, status=status.HTTP_400_BAD_REQUEST)
        if action == "snooze":
            days = _snooze_days(request.data)
            if days is None:
                return Response(
                    {"days": [f"Choose one of {', '.join(map(str, SNOOZE_DAY_CHOICES))} days."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            apply = lambda pk: snooze_alert(request.user, pk, days)  # noqa: E731
        elif action == "resolve":
            apply = lambda pk: resolve_alert(request.user, pk)  # noqa: E731
        elif action == "reopen":
            apply = lambda pk: reopen_alert(request.user, pk)  # noqa: E731
        elif action == "unsnooze":
            apply = lambda pk: unsnooze_alert(request.user, pk)  # noqa: E731
        else:
            return Response(
                {"action": ["Use resolve, reopen, snooze or unsnooze."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        updated, failed = [], []
        for pk in dict.fromkeys(str(i) for i in ids):
            (updated if apply(pk) else failed).append(pk)
        return Response({"action": action, "updated": updated, "failed": failed})


class AlertRecordCommitmentView(APIView):
    """
    From a commitment due-date alert: optionally record an expense transaction
    (included in utilization) and mark the installment paid.
    """

    def post(self, request, pk):
        uid = user_id(request.user)
        alert = BudgetAlertFS.get(pk)
        if not alert or alert.user_id != uid:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if alert.is_resolved:
            return Response({"detail": "Alert already resolved."}, status=status.HTTP_400_BAD_REQUEST)

        record_expense = request.data.get("record_expense", True)
        if record_expense in (False, "false", "0", 0):
            resolve_alert(request.user, pk)
            return Response({"id": pk, "recorded": False, "is_resolved": True})

        # The chosen account, else the default expense account.
        acc, acc_err = _payment_account(uid, request.data)
        if acc_err:
            return Response(acc_err, status=status.HTTP_400_BAD_REQUEST)

        commitment_id = (getattr(alert, "commitment_id", "") or "").strip()
        schedule_line_id = (getattr(alert, "schedule_line_id", "") or "").strip()
        if not commitment_id and str(alert.category_id or "").startswith("commitment:"):
            commitment_id = alert.category_id.split(":", 1)[1]
        if not schedule_line_id and alert.fingerprint:
            parts = str(alert.fingerprint).split("|")
            if len(parts) >= 3 and parts[1] == "due":
                schedule_line_id = parts[2]

        if not commitment_id or not schedule_line_id:
            return Response(
                {"detail": "Alert is missing commitment installment details."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        c = CommitmentFS.get(commitment_id)
        if not c or c.user_id != uid:
            return Response({"commitment_id": ["Commitment not found."]}, status=status.HTTP_400_BAD_REQUEST)

        progress = schedule_progress(c)
        paid_line = next(
            (l for l in progress["lines"] if l.pk == schedule_line_id and l.status == "outstanding"),
            None,
        )
        if not paid_line:
            return Response(
                {"commitment_id": ["This installment is no longer outstanding."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Category from the request or the commitment; the merchant is optional.
        sub, cat_err = _commitment_payment_category(request.user, c, request.data)
        if cat_err:
            return Response(cat_err, status=status.HTTP_400_BAD_REQUEST)
        category_id = sub.pk

        ext_id = f"commitment_line:{schedule_line_id}"
        if TransactionFS.exists_by_external_id(uid, ext_id):
            resolve_alert(request.user, pk)
            return Response(
                {"detail": "Transaction already recorded for this installment.", "recorded": False},
                status=status.HTTP_409_CONFLICT,
            )

        due_raw = (getattr(alert, "due_date", "") or "").strip()
        payment_raw = (request.data.get("payment_date") or "").strip()
        if payment_raw:
            try:
                txn_date = date.fromisoformat(payment_raw[:10])
            except ValueError:
                txn_date = date.today()
        else:
            # Payment recorded now — use today so it appears in current month lists
            txn_date = date.today()
        amount = paid_line.amount
        name = (getattr(alert, "commitment_name", "") or c.name or "Commitment").strip()

        t = TransactionFS(
            user_id=uid,
            date=txn_date,
            month=get_month_str(txn_date),
            description=name[:500],
            category_id=category_id,
            classification=None,
            amount=amount,
            currency=getattr(c, "currency", None) or "USD",
            note=f"Commitment payment — {name}",
            time=datetime.now().strftime("%H:%M"),
            direction="expense",
            source_account=acc.name if acc else "",
            income_source_id=acc.pk if acc else "",
            commitment_id=commitment_id,
            schedule_line_id=schedule_line_id,
            external_id=ext_id,
            include_in_utilization=True,
        )
        t.save()
        mark_line_paid(paid_line, txn_date)
        refresh_alerts_for_user(request.user, txn_date.year, txn_date.month, force=True)
        resolve_alert(request.user, pk)
        return Response(
            {
                "id": t.pk,
                "recorded": True,
                "transaction": transaction_to_dict(t),
                "alert_id": pk,
                "is_resolved": True,
            },
            status=status.HTTP_201_CREATED,
        )


class AlertCountView(APIView):
    def get(self, request):
        # "count" stays the badge number (open, not snoozed); the rest feed the alert tabs.
        counts = alert_counts(request.user)
        return Response({"count": counts["open"], **counts})


class AccountListCreateView(APIView):
    """User financial accounts (bank, card, wallet) used on transactions."""

    def get(self, request):
        uid = user_id(request.user)
        active_only = request.query_params.get("active") == "1"
        rows = IncomeSourceFS.list_by_user(uid, active_only=active_only)
        return Response([_account_to_dict(s) for s in rows])

    def post(self, request):
        serializer = IncomeSourceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        name = cd["name"].strip()
        if not name:
            return Response({"name": ["Name is required."]}, status=status.HTTP_400_BAD_REQUEST)
        uid = user_id(request.user)
        clash = [s for s in IncomeSourceFS.list_by_user(uid) if s.name.lower() == name.lower()]
        if clash:
            return Response({"name": ["An account with this name already exists."]}, status=status.HTTP_400_BAD_REQUEST)
        s = IncomeSourceFS(
            user_id=uid,
            name=name,
            account_type=cd.get("account_type", "bank"),
            order=cd.get("order", 0),
            is_active=cd.get("is_active", True),
            is_default_for_expenses=cd.get("is_default_for_expenses", False),
        )
        if s.is_default_for_expenses:
            _clear_expense_default_accounts(uid)
        elif not any(getattr(a, "is_default_for_expenses", False) for a in IncomeSourceFS.list_by_user(uid)):
            s.is_default_for_expenses = True
        s.save()
        return Response(_account_to_dict(s), status=status.HTTP_201_CREATED)


class AccountDetailView(APIView):
    def patch(self, request, pk):
        uid = user_id(request.user)
        s = IncomeSourceFS.get(pk)
        if not s or s.user_id != uid:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = IncomeSourceSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        if "name" in cd:
            name = cd["name"].strip()
            if not name:
                return Response({"name": ["Name is required."]}, status=status.HTTP_400_BAD_REQUEST)
            clash = [
                x for x in IncomeSourceFS.list_by_user(uid)
                if x.pk != pk and x.name.lower() == name.lower()
            ]
            if clash:
                return Response({"name": ["An account with this name already exists."]}, status=status.HTTP_400_BAD_REQUEST)
            s.name = name
        if "account_type" in cd:
            s.account_type = cd["account_type"]
        if "order" in cd:
            s.order = cd["order"]
        if "is_active" in cd:
            s.is_active = cd["is_active"]
            if not s.is_active:
                s.is_default_for_expenses = False
        if "is_default_for_expenses" in cd:
            s.is_default_for_expenses = bool(cd["is_default_for_expenses"])
            if s.is_default_for_expenses:
                _clear_expense_default_accounts(uid, except_pk=pk)
        s.save()
        return Response(_account_to_dict(s))

    def delete(self, request, pk):
        uid = user_id(request.user)
        s = IncomeSourceFS.get(pk)
        if not s or s.user_id != uid:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        s.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# Backward-compatible aliases
IncomeSourceListCreateView = AccountListCreateView
IncomeSourceDetailView = AccountDetailView


class MerchantLinkListCreateView(APIView):
    def get(self, request):
        uid = user_id(request.user)
        links = MerchantCategoryLinkFS.list_by_user(uid)
        groups_list, categories_by_id = categories_and_groups_for_user(request.user)
        groups = {g.pk: g for g in groups_list}
        return Response([_merchant_link_dict(l, categories_by_id, groups) for l in links])

    def post(self, request):
        serializer = MerchantLinkSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        uid = user_id(request.user)
        keyword = cd["keyword"].strip()
        category_id = cd["category_id"]
        cat = _require_subcategory(request.user, category_id)
        if not cat:
            return Response(
                {"category_id": [_category_id_field_error(request.user, category_id)]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Upsert: if same keyword exists for user, update category
        existing = next(
            (l for l in MerchantCategoryLinkFS.list_by_user(uid) if l.keyword.lower() == keyword.lower()),
            None,
        )
        if existing:
            existing.category_id = category_id
            existing.keyword = keyword
            existing.save()
            link = existing
            created = False
        else:
            link = MerchantCategoryLinkFS(keyword=keyword, category_id=category_id, user_id=uid)
            link.save()
            created = True

        updated = 0
        if cd.get("apply_unmatched", True):
            updated = apply_merchant_link_to_transactions(
                request.user,
                keyword,
                category_id,
                transaction_ids=cd.get("transaction_ids") or None,
            )
            trigger_budget_alerts(request.user)

        return Response(
            {"id": link.pk, "created": created, "transactions_updated": updated},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class MerchantLinkDetailView(APIView):
    def delete(self, request, pk):
        uid = user_id(request.user)
        link = MerchantCategoryLinkFS.get(pk)
        if not link or link.user_id != uid:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        link.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class TypeMapListView(APIView):
    def get(self, request):
        uid = user_id(request.user)
        effective = TypeCategoryMapFS.get_map_for_user(uid)
        categories = {c.pk: c for c in visible_categories(request.user)}
        groups = {g.pk: g for g in visible_groups(request.user)}
        return Response([
            {
                "consumption_type": ctype,
                "category_id": effective.get(ctype, ""),
                "category_name": (
                    categories[effective[ctype]].name
                    if effective.get(ctype) in categories
                    else ""
                ),
                "group_id": (
                    categories[effective[ctype]].group_id
                    if effective.get(ctype) in categories
                    else ""
                ),
                "group_name": (
                    groups.get(categories[effective[ctype]].group_id).name
                    if effective.get(ctype) in categories
                    and categories[effective[ctype]].group_id in groups
                    else ""
                ),
            }
            for ctype in CONSUMPTION_TYPES
        ])

    def post(self, request):
        serializer = TypeCategoryMapSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        cat = get_visible_category(request.user, cd["category_id"])
        if not cat:
            return Response({"category_id": ["Subcategory not found."]}, status=status.HTTP_400_BAD_REQUEST)
        uid = user_id(request.user)
        existing = next((m for m in TypeCategoryMapFS.list_by_user(uid) if m.consumption_type == cd["consumption_type"]), None)
        if existing:
            existing.category_id = cd["category_id"]
            existing.save()
            return Response({"id": existing.pk})
        m = TypeCategoryMapFS(user_id=uid, consumption_type=cd["consumption_type"], category_id=cd["category_id"])
        m.save()
        return Response({"id": m.pk}, status=status.HTTP_201_CREATED)


class ThresholdListCreateView(APIView):
    def get(self, request):
        uid = user_id(request.user)
        thresholds = BudgetThresholdFS.list_by_user(uid)
        categories = {c.pk: c for c in visible_categories(request.user)}
        return Response([
            decimal_to_json({
                "id": t.pk,
                "category_id": t.category_id,
                "category_name": categories.get(t.category_id).name if t.category_id and t.category_id in categories else "Global default",
                "warn_pct": t.warn_pct,
                "critical_pct": t.critical_pct,
                "email_enabled": t.email_enabled,
            })
            for t in thresholds
        ])

    def post(self, request):
        serializer = BudgetThresholdSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cd = serializer.validated_data
        uid = user_id(request.user)
        cat_id = (cd.get("category_id") or "").strip() or None
        # Exact match only: get_for_category falls back to the global row, which would
        # make a new category threshold overwrite the global default.
        existing = next(
            (t for t in BudgetThresholdFS.list_by_user(uid) if (t.category_id or None) == cat_id),
            None,
        )
        if existing:
            existing.warn_pct = cd["warn_pct"]
            existing.critical_pct = cd["critical_pct"]
            existing.email_enabled = cd.get("email_enabled", True)
            existing.save()
            return Response({"id": existing.pk})
        t = BudgetThresholdFS(
            user_id=uid,
            category_id=cat_id,
            warn_pct=cd["warn_pct"],
            critical_pct=cd["critical_pct"],
            email_enabled=cd.get("email_enabled", True),
        )
        t.save()
        return Response({"id": t.pk}, status=status.HTTP_201_CREATED)


class ThresholdDeleteView(APIView):
    def delete(self, request, pk):
        uid = user_id(request.user)
        t = BudgetThresholdFS.get(pk)
        if not t or t.user_id != uid:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        t.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
