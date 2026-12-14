"""Expenses blueprint — the cash box and the ledger behind it.

/expenses is a till: money is paid in, and the costs entered there spend it.
Everything logged is a company cost, filed as société or terrain.

Costs raised elsewhere land in the same table and show read-only where they
belong: a service writes "entretien" alongside its record, a stock receipt
writes "pieces". Neither is paid out of this till, so neither touches its
balance. Fuel used to be here too; it is litres in the citerne module now and
carries no money at all.
"""
import calendar
from decimal import Decimal
from datetime import date, datetime

from flask import (Blueprint, abort, flash, redirect, render_template,
                   request, url_for)
from flask_login import current_user, login_required

from app import (cashier_only, current_user_fleet_ids, get_t, has_perm, is_modal_request, log_action,
                 modal_ok, needs_approval, parse_amount, require_perm, super_admin_required,
                 submit_change, with_current_fleet)
from blueprints.notifications import notify
from ledger import charge_accounts, ensure_purse_account, read_code
from models import (cents, CashAccount, CashMovement, CashTransfer, Expense, ExpenseShare, Fleet, ServicePartPurchase, Site,
                    Staff, SupplierInvoice, SupplierPayment, Vehicle, db)

expenses_bp = Blueprint("expenses", __name__)

# Category codes (labels via expense.cat.<code>).
# Fuel used to be logged as an expense on a screen of its own. It is tracked in
# litres by the citerne module now and carries no money, so nothing writes this
# category any more — the code stays to keep old rows out of the cash box.
FUEL_CATEGORY = "fuel"
MAINTENANCE_CATEGORY = "entretien"  # written by the maintenance blueprint only
PARTS_CATEGORY = "pieces"        # written by the stock blueprint only (a receipt)

# A cost is filed by where it happened, not by a kind someone picks: with a
# site it is terrain, without one it is the office. Nobody chooses these — they
# are derived — but they stay as the stored category so old rows still read.
FIELD_CATEGORY = "terrain"
OFFICE_CATEGORY = "societe"

# What manual costs used to be filed under, before the two above. Nothing new
# lands here, but old rows keep theirs so their label still reads.
EXPENSE_CATEGORIES = ["accident", "lavage", "autre"]

# Categories the app writes itself, from its own screens. A cost in one of them
# was not paid out of the cash box, so it never touches its balance.
SYSTEM_CATEGORIES = [FUEL_CATEGORY, MAINTENANCE_CATEGORY, PARTS_CATEGORY]

# How money changes hands, on this page and on every other screen that records
# a payment -- a service, a stock receipt, a supplier's bill. Cash and mobile
# money are the everyday two and lead; a transfer or a cheque is how the larger
# bills get settled.
#
# There is one list rather than a narrower one for the cash box: every way
# listed here is a way the box's float really moves. Older rows keep whatever
# they were saved with -- an "Autre" from before still reads on the list, it
# is simply no longer offered when saving.
PAYMENT_METHODS = ["cash", "mobile_money", "transfer", "cheque"]

# The two halves of the cash book, shown one at a time.
TABS = ("depenses", "mouvements", "a_regler")
# A purchase request settled through the normal cost form: the request's id
# rides beside the columns, like a bill's.
PURCHASE_KEY = "purchase_id"

PER_PAGE = 50   # rows on one screen

# The bill a cost settles travels with the form data, but it is not a column on
# the cost -- it names the instalment written beside it. Approvals pops the same
# key when replaying an approved cost, so it is defined once and imported there.
INVOICE_KEY = "_invoice_id"
# The machines a cost is split over, when there are several. Not a column
# either: the shares are written beside the cost once it exists.
SHARES_KEY = "_vehicle_ids"


def split_evenly(amount, n):
    """`amount` in n parts, to the cent, that add up exactly: the first few
    take the odd cents."""
    base, extra = divmod(int(cents(amount) * 100), n)
    return [Decimal(base + (1 if i < extra else 0)) / 100 for i in range(n)]


def sync_vehicle_shares(expense, vehicle_ids):
    """The cost's shares, rewritten from scratch: an even split over the
    machines when there are two or more, nothing otherwise."""
    expense.shares.clear()
    ids = list(vehicle_ids or [])
    if len(ids) < 2:
        return
    for vid, part in zip(ids, split_evenly(expense.amount, len(ids))):
        expense.shares.append(ExpenseShare(vehicle_id=vid, amount=part))


def for_vehicles(q, vehicle_ids):
    """Costs for any of these machines: on one alone or split over several."""
    return q.filter(db.or_(Expense.vehicle_id.in_(vehicle_ids),
                           Expense.shares.any(ExpenseShare.vehicle_id.in_(vehicle_ids))))


# ── Helpers ──────────────────────────────────────────────────────────────────


def _accessible_fleets():
    fids = current_user_fleet_ids()
    # Archived fleets drop out of the pickers (no new data on a mothballed
    # fleet); existing data stays visible, scoped by current_user_fleet_ids.
    q = Fleet.query.filter(Fleet.is_active.is_(True)).order_by(Fleet.name)
    if fids is not None:
        q = q.filter(Fleet.id.in_(fids))
    return q.all()


def category_label(code):
    """A stored category's name for display. These are not picked any more — a
    cost is filed by its site — so this only labels what other modules write
    and what older rows carry."""
    return get_t().get("expense.cat." + code, code)


def active_sites():
    """The places money gets spent, as the cashier keeps them."""
    return (Site.query.filter(Site.is_active.is_(True))
            .order_by(Site.sort_order, Site.name).all())


def active_accounts(currency="GNF"):
    """Where the box's money comes from and goes back to: the accounts in
    GNF, the box's own money. A dollar account is offered only where dollars
    may move -- a supplier's dollar bill -- by asking for it (currency="USD",
    or None for every currency)."""
    q = CashAccount.query.filter(CashAccount.is_active.is_(True))
    if currency:
        q = q.filter(CashAccount.currency == currency)
    return q.order_by(CashAccount.sort_order, CashAccount.name).all()


def _account_used(account_id):
    from blueprints.accounts import _used_ids
    return account_id in _used_ids()


def method_error(account, method, to_till=False):
    """A localized error when this way of paying is not one the account can
    use -- a bank pays by transfer or cheque, a mobile-money line as mobile
    money -- else None. Nothing is checked without an account."""
    if account is None:
        return None
    allowed = account.methods(to_till)
    if not allowed or method in allowed:
        return None
    t = get_t()
    return t["account.err.method"] % {"account": account.name,
                                        "methods": ", ".join(t["pay." + m] for m in allowed)}


def methods_of(account, base, to_till=False):
    """The ways a form offers for this account: its own, or `base` when it
    has no limit (or none is chosen yet)."""
    allowed = account.methods(to_till) if account is not None else None
    return list(allowed) if allowed else list(base)


def repayable_accounts():
    """What may pay a cost in the box's place: the purses that are owed
    back -- the boss's own money, an agent's advance. Never a bank: the
    company's own accounts pay by transfer or cheque, on the Banque page."""
    return [a for a in active_accounts() if a.is_repayable]


def company_accounts(currency="GNF"):
    """The company's own purses: the banks, the mobile-money line. What the
    Banque page pays from; never one that is owed back. In GNF unless asked
    otherwise (None: every currency)."""
    return [a for a in active_accounts(currency) if not a.is_repayable]


def open_invoices(current=None, currency="GNF"):
    """Supplier bills a cost can settle: the ones still owing something, plus
    whichever this cost already settles, so editing a cost that closed a bill
    does not drop the bill out of its own picker. In GNF by default -- the
    cash box pays nothing in dollars; `currency` asks for another money."""
    rows = [i for i in SupplierInvoice.query.order_by(SupplierInvoice.date.desc()).all()
            if i.remaining > 0 and (i.currency or "GNF") == currency]
    if current is not None and current not in rows:
        rows.insert(0, current)
    return rows


def active_staff():
    """Who a cost can be recorded for. Someone who has left keeps the costs
    already against their name, they are simply no longer offered."""
    return (Staff.query.filter(Staff.is_active.is_(True))
            .order_by(Staff.last_name, Staff.first_name).all())


def _accessible_vehicles():
    """Machines a cost can be pinned to. A deleted machine keeps its costs but
    is no longer offered."""
    q = Vehicle.query.filter(Vehicle.deleted_at.is_(None))
    fids = current_user_fleet_ids()
    if fids is not None:
        q = q.filter(Vehicle.fleet_id.in_(fids))
    return q.order_by(Vehicle.code).all()


def _ids(name):
    """Repeated query params as ints — the filters are tick boxes, so a site or
    a machine can be asked for several at a time."""
    out = []
    for raw in request.args.getlist(name):
        try:
            out.append(int(raw))
        except (TypeError, ValueError):
            pass
    return out


def _scoped_expenses():
    """Ledger rows the user may see: the costs of their own fleets, plus the
    company costs (no fleet), which anyone allowed on this page can see."""
    q = Expense.query
    fids = current_user_fleet_ids()
    if fids is not None:
        q = q.filter(db.or_(Expense.fleet_id.in_(fids), Expense.fleet_id.is_(None)))
    return q


def _get_expense_or_404(xid):
    x = db.session.get(Expense, xid)
    if not x:
        abort(404)
    fids = current_user_fleet_ids()
    # A company cost (no fleet) is readable by anyone who may see expenses.
    if fids is not None and x.fleet_id is not None and x.fleet_id not in fids:
        abort(403)
    return x


def _valid_date(s):
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _common_fields(t, methods=None):
    """Date, amount and payment fields shared by both screens.
    Returns (dict, None) or (None, error)."""
    date_str = (request.form.get("date") or "").strip()
    if not date_str or not _valid_date(date_str):
        return None, t["expense.err.date_required"]

    amount = parse_amount(request.form.get("amount"))
    if amount is None or amount <= 0:
        return None, t["expense.err.amount_required"]

    method = (request.form.get("payment_method") or "").strip()
    if method not in (methods or PAYMENT_METHODS):
        return None, t["expense.err.payment_required"]

    return dict(
        date=date_str,
        amount=amount,
        currency="GNF",
        payment_method=method,
        payment_reference=(request.form.get("payment_reference") or "").strip() or None,
        supplier=(request.form.get("supplier") or "").strip() or None,
        description=(request.form.get("description") or "").strip() or None,
    ), None


def _read_expense_form(expense):
    """A cash cost: what it was, where, for which machine, and how it was paid.

    Nothing is asked that can be worked out. The category is not picked — a cost
    with a site is terrain, one without is the office — and the part count is
    offered only where it makes sense, on a cost that happened somewhere.

    Returns (data, None) or (None, err).
    """
    t = get_t()
    common, error = _common_fields(t)
    if error:
        return None, error

    site_id = request.form.get("site_id", type=int) or None
    if site_id and not Site.query.filter_by(id=site_id, is_active=True).first():
        return None, t.get("site.err.unknown", "Choisissez un site actif.")

    # A machine belongs to a cost that happened somewhere. With no site this is
    # the office's own spending, which is for no machine -- the form hides the
    # field, and the rule is held here too so it is true either way.
    # Several machines may be ticked: the cost is then split evenly between
    # them. One machine is the cost's own, as before.
    vehicle_ids = []
    if site_id:
        for raw in request.form.getlist("vehicle_ids") + request.form.getlist("vehicle_id"):
            if raw.isdigit() and int(raw) not in vehicle_ids:
                vehicle_ids.append(int(raw))
    fids = current_user_fleet_ids()
    for vid in vehicle_ids:
        v = db.session.get(Vehicle, vid)
        if not v or (fids is not None and v.fleet_id not in fids):
            return None, t["expense.err.vehicle_required"]

    # Which purse it came out of. Empty means the cash in the box, which is the
    # ordinary case and the default on the form. Otherwise one that is owed
    # back: the company's own accounts pay from the Banque page.
    account_id = request.form.get("account_id", type=int) or None
    if account_id and not CashAccount.query.filter_by(id=account_id, is_active=True, is_repayable=True).first():
        return None, t["caisse.err.repayable_only"]

    # The supplier's bill this cost settles, when it settles one. The cash
    # box's money reaches a bill only through here: the invoice screen cannot
    # claim the box paid, so the same money is never entered twice.
    invoice_id = request.form.get("invoice_id", type=int) or None
    if invoice_id:
        inv = db.session.get(SupplierInvoice, invoice_id)
        if not inv or (inv.currency or "GNF") != "GNF":
            # The box pays in GNF: a dollar bill is paid from a dollar account.
            return None, t["expense.err.invoice"]
        # What is left on the bill, counting every instalment except the one
        # this cost already carries -- otherwise editing a cost downwards
        # would be blocked by its own payment.
        mine = expense.supplier_payment if expense is not None else None
        others = sum(p.amount or 0 for p in inv.payments
                     if mine is None or p.id != mine.id)
        if common["amount"] > (inv.amount or 0) - others:
            return None, t["expense.err.invoice_overpaid"]

    # Who the money went out for -- an advance, a mission, a phone bill. Most
    # costs are for nobody in particular, so it stays optional.
    staff_id = request.form.get("staff_id", type=int) or None
    if staff_id and not Staff.query.filter_by(id=staff_id, is_active=True).first():
        return None, t["expense.err.staff"]

    # The account on the plan, for the journal. Optional: picked now or when
    # the comptable reviews the month.
    ledger_code, ok = read_code(request.form, allowed=charge_accounts())
    if not ok:
        return None, t["ledger.err.unknown"]

    if invoice_id:
        # A settlement is money against a bill, nothing more: no site, no
        # machine, no person, and its code is the supplier's (set on sync).
        site_id = staff_id = None
        vehicle_ids = []
        ledger_code = None

    # Settling a request from a service: the cost is that purchase's, on
    # that machine, and the request is marked settled once the cost exists.
    purchase_id = request.form.get("purchase_id", type=int) or None
    if purchase_id:
        pr = db.session.get(ServicePartPurchase, purchase_id)
        if pr is None or pr.state != "pending":
            return None, t["caisse.err.request_gone"]
        vehicle_ids = [pr.record.vehicle_id]
        common["description"] = common.get("description") or ("%s — %s" % (pr.description, pr.supplier) if pr.supplier else pr.description)

    vehicle_id = vehicle_ids[0] if len(vehicle_ids) == 1 else None
    common.update(vehicle_id=vehicle_id, fleet_id=None, label=None, operator=None, driver_id=None,
                  supplier=None, site_id=site_id, liters=None,
                  account_id=account_id, staff_id=staff_id, ledger_code=ledger_code,
                  category=FIELD_CATEGORY if site_id else OFFICE_CATEGORY)
    # Not a column on the cost: it names the bill the instalment belongs to,
    # and rides beside the data rather than in it.
    common[INVOICE_KEY] = invoice_id
    common[PURCHASE_KEY] = purchase_id
    common[SHARES_KEY] = vehicle_ids
    return common, None


def settle_purchase(expense, purchase_id):
    """The request from a service this cost settles: marked settled, tied
    to the cost. Nothing else moves; the cost itself is the money."""
    if not purchase_id:
        return
    pr = db.session.get(ServicePartPurchase, purchase_id)
    if pr is None or pr.state != "pending":
        return
    pr.state = "settled"
    pr.expense_id = expense.id
    pr.settled_at = datetime.utcnow()
    notify(pr.requested_by, "info.parts_settled", url_for("maintenance.records"),
           what=pr.description, amount="{:,}".format(pr.amount or 0).replace(",", " "))


def sync_invoice_payment(expense, invoice_id):
    """Keep the instalment that pairs with a cost settling a supplier's bill.

    The bill and the cash box describe the same money, so only one of them may
    be written by hand: the cost is entered here, and the instalment is its
    mirror -- written, corrected and deleted with it, never on its own. On the
    invoice screen it shows as the box's and cannot be touched.

    Called after every write to a cost. Clearing the bill removes the line.
    """
    pay = expense.supplier_payment
    if not invoice_id:
        if pay is not None:
            db.session.delete(pay)
            expense.supplier_payment = None
        return
    if pay is None:
        pay = SupplierPayment(created_by=expense.created_by)
        expense.supplier_payment = pay
        db.session.add(pay)
    pay.invoice_id = invoice_id
    pay.date = expense.date
    pay.amount = expense.amount
    pay.method = expense.payment_method
    pay.reference = expense.payment_reference
    # A cost an account paid directly is an instalment from that account.
    pay.account_id = expense.account_id
    # Settling a bill clears the supplier's debt: the cost and its mirror
    # are coded to his account, whatever the picker said. The bill keeps
    # the charge. No account yet -- the comptable has not associated one on
    # his form -- leaves them uncoded; they are coded when he does.
    inv = db.session.get(SupplierInvoice, invoice_id)
    if inv and inv.supplier:
        code = inv.supplier.ledger_code
        pay.ledger_code = code
        if code:
            expense.ledger_code = code


def sync_account_movement(expense):
    """Keep the money-in that pairs with a cost an account paid directly.

    The box never held that money: the account advanced it and the cost spent
    it the same day. Writing only the cost would make the box read emptier than
    it is, so the matching money-in is written beside it and the balance comes
    out where it started -- in, then straight out, nothing left over. It is the
    same two lines the cashier used to enter by hand, in one gesture.

    Called after every write to a cost. Clearing the account removes the line.
    """
    mv = expense.cash_movement
    if not expense.account_id:
        if mv is not None:
            db.session.delete(mv)
            expense.cash_movement = None
        return
    if mv is None:
        mv = CashMovement(kind="depot", created_by=expense.created_by)
        expense.cash_movement = mv
        db.session.add(mv)
    mv.account_id = expense.account_id
    mv.date = expense.date
    mv.amount = expense.amount
    mv.currency = expense.currency
    mv.method = expense.payment_method
    mv.reference = expense.payment_reference


def _form_context(expense):
    # The site of the last cost logged, to save picking the same one all day.
    last = (Expense.query.filter(Expense.site_id.isnot(None))
            .order_by(Expense.id.desc()).first())
    # A request from a service to settle: the form opens filled with what
    # was bought, and the cashier says how it was paid.
    purchase = None
    pid = request.args.get("purchase_id", type=int) if expense is None else None
    if pid:
        purchase = db.session.get(ServicePartPurchase, pid)
        if purchase is None or purchase.state != "pending":
            purchase = None
    return {
        "purchase": purchase,
        "payment_methods": PAYMENT_METHODS,
        "accounts": repayable_accounts(),
        "sites": active_sites(),
        "vehicles": _accessible_vehicles(),
        "staff": active_staff(),
        "invoices": open_invoices(
            expense.supplier_payment.invoice if expense is not None
            and expense.supplier_payment else None),
        "last_site_id": last.site_id if last else None,
        "ledger_accounts": charge_accounts(),
        "today": date.today().isoformat(),
    }


def _render_expense_form(expense, error=None):
    tpl = "_expense_form.html" if is_modal_request() else "expense_form.html"
    status = 422 if (error and is_modal_request()) else 200
    return render_template(tpl, expense=expense, error=error, **_form_context(expense)), status


# ── Routes ───────────────────────────────────────────────────────────────────


def _cash_expenses():
    """The costs that come out of the cash box: the ones entered on this page.
    A service's cost and a stock receipt are in the ledger too, but they are not
    paid out of this float, so they never touch its balance."""
    return _scoped_expenses().filter(Expense.category.notin_(SYSTEM_CATEGORIES))


# The box's opening balance: what the till held the day the app started
# following it, kept as two settings. Lines dated before that day are
# already in it and count no more.
TILL_OPENING_KEY = "caisse.opening_balance"
TILL_OPENING_DATE_KEY = "caisse.opening_date"


def till_opening():
    """(amount, date) of the box's opening balance, or (0, None)."""
    from models import AppSetting
    d = db.session.get(AppSetting, TILL_OPENING_DATE_KEY)
    a = db.session.get(AppSetting, TILL_OPENING_KEY)
    if not d or not d.value:
        return 0, None
    try:
        return (Decimal(a.value) if a and a.value else 0), d.value
    except (ArithmeticError, ValueError):
        return 0, d.value


def set_till_opening(amount, day, user_id=None):
    from models import AppSetting
    for key, val, label in ((TILL_OPENING_KEY, "" if amount is None else str(amount), "Solde à nouveau de la caisse"),
                            (TILL_OPENING_DATE_KEY, day or "", "Date du solde à nouveau de la caisse")):
        row = db.session.get(AppSetting, key)
        if row is None:
            row = AppSetting(key=key, value=val, label=label, category="caisse")
            db.session.add(row)
        row.value = val
        row.updated_by = user_id


# What leaves the box without being a cost: money given back to an account,
# and advances lent to staff (paid back from their salary).
OUT_KINDS = ("retrait", "avance", "prime", "salaire")
# What the Paie button records: money to staff that their salary settles.
PAY_KINDS = ("avance", "prime")


def _movement_total(kind, since=None):
    kinds = OUT_KINDS if kind == "out" else (kind,)
    q = db.session.query(db.func.coalesce(db.func.sum(CashMovement.amount), 0)).filter(CashMovement.kind.in_(kinds))
    if since:
        q = q.filter(CashMovement.date >= since)
    return q.scalar() or 0


def cash_balance():
    """What is left in the box: the opening balance, plus paid in, less taken
    back out, less spent, from the opening day on. Not bounded by the period
    on screen — a balance carries over."""
    opening, since = till_opening()
    sq = db.session.query(db.func.coalesce(db.func.sum(Expense.amount), 0)).filter(
        Expense.category.notin_(SYSTEM_CATEGORIES))
    if since:
        sq = sq.filter(Expense.date >= since)
    spent = sq.scalar() or 0
    return opening + _movement_total("depot", since) - _movement_total("out", since) - spent


def account_balances():
    """Per account: what the box has taken from it, less what it has given back.

    On a repayable account that figure is what is still owed — the boss's own
    money sitting in the till, an agent waiting to be paid back. On the
    company's own account it is simply what the house has put in.
    """
    rows = (db.session.query(
                CashMovement.account_id, CashMovement.kind,
                db.func.coalesce(db.func.sum(CashMovement.amount), 0))
            .filter(CashMovement.account_id.isnot(None))
            .group_by(CashMovement.account_id, CashMovement.kind).all())
    per = {}
    for acc_id, kind, amount in rows:
        e = per.setdefault(acc_id, {"in": 0, "out": 0})
        e["in" if kind == "depot" else "out"] += cents(amount or 0)
    out = []
    for acc in CashAccount.query.order_by(CashAccount.sort_order,
                                          CashAccount.name).all():
        e = per.get(acc.id)
        if not e:
            continue
        # The cashier sees what is owed back, not the company's accounts.
        if cashier_only() and not acc.is_repayable:
            continue
        out.append({"account": acc, "in": e["in"], "out": e["out"],
                    "balance": e["in"] - e["out"]})
    return out


def _period_bounds():
    """The window the page and the report both read: one from/to, nothing else.

    Landing on the page with nothing asked for shows the current month, which
    is what someone opening a cash book wants to see. Clearing either end opens
    that side — "everything since March" is a normal thing to ask for — and a
    cleared field stays cleared rather than snapping back to the month.
    """
    today = date.today()
    first = today.replace(day=1).isoformat()
    last = today.replace(
        day=calendar.monthrange(today.year, today.month)[1]).isoformat()
    if "date_from" in request.args or "date_to" in request.args:
        df = (request.args.get("date_from") or "").strip()
        dt = (request.args.get("date_to") or "").strip()
        return (df if _valid_date(df) else None,
                dt if _valid_date(dt) else None, df, dt)
    return first, last, first, last


@expenses_bp.route("/expenses")
@login_required
@require_perm("expense.view")
def index():
    """Everything except fuel, which has its own screen.

    Filtered by period first: a ledger without one shows the last N rows and a
    total nobody can compare to anything.
    """
    start, end, date_from, date_to = _period_bounds()
    site_ids, vehicle_ids, account_ids = _ids("site"), _ids("vehicle"), _ids("account")
    staff_ids = _ids("staff")

    q = _cash_expenses()
    if start:
        q = q.filter(Expense.date >= start)
    if end:
        q = q.filter(Expense.date <= end)
    if site_ids:
        q = q.filter(Expense.site_id.in_(site_ids))
    if vehicle_ids:
        q = for_vehicles(q, vehicle_ids)
    # A cost carries an account only when that account paid it directly.
    if account_ids:
        q = q.filter(Expense.account_id.in_(account_ids))
    if staff_ids:
        q = q.filter(Expense.staff_id.in_(staff_ids))
    search = (request.args.get("q") or "").strip()
    if search:
        # What someone actually remembers about a cost: a word from what was
        # written down, or the reference on the receipt.
        like = "%" + search + "%"
        q = q.filter(db.or_(Expense.description.ilike(like),
                            Expense.label.ilike(like),
                            Expense.payment_reference.ilike(like)))

    # The totals are read off the query, not off the page. They used to be
    # summed from the 300 rows the screen happened to hold, so past 300 costs in
    # a period the figure at the top was quietly short.
    amounts = q.with_entities(Expense.amount).subquery()
    spent = db.session.query(
        db.func.coalesce(db.func.sum(amounts.c.amount), 0)).scalar() or 0
    pagination = q.order_by(Expense.date.desc(), Expense.id.desc()).paginate(
        page=request.args.get("page", 1, type=int), per_page=PER_PAGE,
        error_out=False)
    expenses = pagination.items

    mq = CashMovement.query
    if start:
        mq = mq.filter(CashMovement.date >= start)
    if end:
        mq = mq.filter(CashMovement.date <= end)
    if account_ids:
        mq = mq.filter(CashMovement.account_id.in_(account_ids))
    # A site or a machine is a property of a cost, never of a movement, so those
    # two filters live under the costs tab and leave this list alone. Blanking it
    # instead would empty the other tab for a reason not visible from it.
    # Summed by the database, so the figures stay right once this list is paged.
    def _moved(kind):
        kinds = OUT_KINDS if kind == "out" else (kind,)
        sub = mq.filter(CashMovement.kind.in_(kinds)).with_entities(
            CashMovement.amount.label("v")).subquery()
        return int(db.session.query(
            db.func.coalesce(db.func.sum(sub.c.v), 0)).scalar() or 0)

    deposited, withdrawn = _moved("depot"), _moved("out")
    mpagination = (mq.order_by(CashMovement.date.desc(), CashMovement.id.desc())
                   .paginate(page=request.args.get("page", 1, type=int),
                             per_page=PER_PAGE, error_out=False))
    movements = mpagination.items

    # The tab lives in the address, not in the page: every filter press reloads,
    # and an unremembered tab would drop you back on the costs each time.
    # The requests from services waiting for the box: parts bought outside,
    # each settled through the cost form, or refused.
    requests = (ServicePartPurchase.query.filter_by(state="pending")
                .order_by(ServicePartPurchase.created_at.desc()).all())
    requests_total = sum(r.amount for r in requests)
    # Money Facturation sent from a company account, waiting to be counted.
    transfers = (CashTransfer.query.filter_by(status="sent")
                 .order_by(CashTransfer.date, CashTransfer.id).all())

    tab = request.args.get("tab")
    if tab not in TABS:
        # Asking about an account empties the costs, asking about a site or a
        # machine empties the movements. Open on the side that has something.
        tab = ("mouvements" if mpagination.total and not pagination.total
               else "depenses")
    kept = request.args.to_dict(flat=False)
    kept.pop("tab", None)
    # Switching tab or printing starts at the top of the list, not on page 4 of
    # the one you were reading.
    kept.pop("page", None)
    tab_urls = {name: url_for("expenses.index", tab=name, **kept) for name in TABS}
    # What a report link carries: the filters, never the tab or an earlier part.
    report_args = {k: v for k, v in kept.items() if k != "part"}

    return render_template(
        "expenses.html", expenses=expenses, movements=movements,
        pagination=pagination, mpagination=mpagination, search=search,
        tab=tab, tab_urls=tab_urls, report_args=report_args,
        requests=requests, requests_total=requests_total, transfers=transfers,
        total=spent, count=pagination.total,
        deposited=deposited, withdrawn=withdrawn,
        balance=cash_balance(), accounts_summary=account_balances(),
        date_from=date_from, date_to=date_to,
        sites=active_sites(), vehicles=_accessible_vehicles(),
        accounts=repayable_accounts() if cashier_only() else active_accounts(), staff=active_staff(),
        site_ids=site_ids, vehicle_ids=vehicle_ids, account_ids=account_ids,
        staff_ids=staff_ids,
        maintenance_category=MAINTENANCE_CATEGORY)


@expenses_bp.route("/expenses/new", methods=["GET", "POST"])
@login_required
@require_perm("expense.create")
def new():
    t = get_t()
    if request.method == "POST":
        data, error = _read_expense_form(None)
        if error:
            return _render_expense_form(None, error)
        if needs_approval("expense.create"):
            submit_change(resource_type="expense", action="create",
                          fleet_id=data["fleet_id"], payload=data)
            flash("success|" + t["expense.submitted"])
            return modal_ok() if is_modal_request() else redirect(url_for("expenses.index"))
        invoice_id = data.pop(INVOICE_KEY, None)
        purchase_id = data.pop(PURCHASE_KEY, None)
        vehicle_ids = data.pop(SHARES_KEY, None)
        x = Expense(created_by=current_user.id, **data)
        db.session.add(x)
        sync_vehicle_shares(x, vehicle_ids)
        db.session.flush()
        sync_account_movement(x)
        sync_invoice_payment(x, invoice_id)
        settle_purchase(x, purchase_id)
        log_action("CREATE", "expense", resource_id=x.id, fleet_id=x.fleet_id,
                   detail=f"Logged {x.category} expense {x.amount} GNF")
        db.session.commit()
        flash("success|" + t["expense.created"])
        return modal_ok() if is_modal_request() else redirect(url_for("expenses.index"))
    return _render_expense_form(None)


@expenses_bp.route("/caisse/solde-a-nouveau", methods=["GET", "POST"])
@login_required
@require_perm("expense.create")
def opening():
    """What the box held the day the app started following it, and that
    day. Taken away, every line counts again from the first."""
    t = get_t()
    error = None
    amount, day = till_opening()
    if request.method == "POST" and request.form.get("clear"):
        set_till_opening(None, None, current_user.id)
        log_action("UPDATE", "setting", detail="Cash box opening balance removed")
        db.session.commit()
        flash("success|" + t["fund.opening_cleared"])
        return modal_ok() if is_modal_request() else redirect(url_for("expenses.index"))
    if request.method == "POST":
        raw = (request.form.get("opening_balance") or "").strip().replace("−", "-")
        new_day = (request.form.get("opening_date") or "").strip()
        try:
            new_amount = parse_amount(raw) if raw else 0
            if new_amount is None:
                raise ValueError
        except (TypeError, ValueError):
            new_amount, error = None, t["expense.err.amount"]
        if not error and not _valid_date(new_day):
            error = t["fund.err.opening_date"]
        if not error:
            set_till_opening(new_amount, new_day, current_user.id)
            log_action("UPDATE", "setting", detail="Cash box opening balance set to %s GNF on %s" % (new_amount, new_day))
            db.session.commit()
            flash("success|" + t["fund.opening_saved"])
            return modal_ok() if is_modal_request() else redirect(url_for("expenses.index"))
        amount, day = raw, new_day
    tpl = "_caisse_opening_form.html" if is_modal_request() else "caisse_opening_form.html"
    status = 422 if (error and is_modal_request()) else 200
    return render_template(tpl, error=error, amount=amount, day=day, today=date.today().isoformat()), status


@expenses_bp.route("/expenses/requests/<int:pid>/refuse", methods=["POST"])
@login_required
@require_perm("expense.create")
def request_refuse(pid):
    """A request the box will not pay: it stays on the service, marked so,
    with the cashier's word on why."""
    t = get_t()
    pr = db.session.get(ServicePartPurchase, pid)
    if pr is None:
        abort(404)
    if pr.state == "pending":
        pr.state = "refused"
        pr.refused_note = (request.form.get("note") or "").strip()[:255] or None
        notify(pr.requested_by, "info.parts_refused", url_for("maintenance.records"),
               what=pr.description, note=(" — " + pr.refused_note) if pr.refused_note else "")
        log_action("UPDATE", "service_part_purchase", resource_id=pid,
                   detail="Refused purchase request #%s (%s GNF)" % (pid, pr.amount))
        db.session.commit()
        flash("success|" + t["caisse.request_refused"])
    return redirect(url_for("expenses.index", tab="a_regler"))


@expenses_bp.route("/caisse/envois/<int:tid>/recu", methods=["POST"])
@login_required
@require_perm("expense.create")
def transfer_receive(tid):
    """The cashier counts what Facturation sent and types what she counted.
    Only the very amount sent is taken: anything else is refused with both
    figures, and the sending waits until it is corrected or said not to have
    come. Taking it writes the money-in, tied to the sending."""
    t = get_t()
    back = url_for("expenses.index", tab="a_regler")
    x = db.session.get(CashTransfer, tid)
    if x is None:
        abort(404)
    if x.status != "sent":
        flash("error|" + t["transfer.err.answered"])
        return redirect(back)
    counted = parse_amount(request.form.get("amount"))
    if counted is None or counted <= 0:
        flash("error|" + t["expense.err.amount_required"])
        return redirect(back)
    if counted != x.amount:
        fmt = lambda n: "{:,}".format(n).replace(",", " ")
        flash("error|" + t["transfer.err.mismatch"] % {"counted": fmt(counted), "sent": fmt(x.amount)})
        return redirect(back)
    now = datetime.utcnow()
    m = CashMovement(kind="depot", date=date.today().isoformat(), amount=x.amount, currency="GNF",
                     method=x.method if x.method in PAYMENT_METHODS else "cash",
                     account_id=x.account_id, reference=x.reference,
                     note=x.note or t["transfer.movement_note"], transfer_id=x.id,
                     created_by=current_user.id)
    db.session.add(m)
    x.status, x.received_by, x.received_at = "received", current_user.id, now
    notify(x.created_by, "info.transfer_received", url_for("accounts.detail", aid=x.account_id),
           amount="{:,}".format(x.amount).replace(",", " "))
    db.session.flush()
    log_action("UPDATE", "cash_transfer", resource_id=x.id,
               detail="Cash box received %s GNF sent from account #%s" % (x.amount, x.account_id))
    db.session.commit()
    flash("success|" + t["transfer.received"])
    return redirect(back)


@expenses_bp.route("/caisse/envois/<int:tid>/pas-recu", methods=["POST"])
@login_required
@require_perm("expense.create")
def transfer_refuse(tid):
    """The money never came: the sending is cancelled, the account gets it
    back, and Facturation is told why."""
    t = get_t()
    back = url_for("expenses.index", tab="a_regler")
    x = db.session.get(CashTransfer, tid)
    if x is None:
        abort(404)
    if x.status != "sent":
        flash("error|" + t["transfer.err.answered"])
        return redirect(back)
    reason = (request.form.get("reason") or "").strip()[:255]
    if not reason:
        flash("error|" + t["transfer.err.reason"])
        return redirect(back)
    x.status, x.refused_by, x.refused_at, x.refused_note = "refused", current_user.id, datetime.utcnow(), reason
    notify(x.created_by, "info.transfer_refused", url_for("accounts.detail", aid=x.account_id),
           amount="{:,}".format(x.amount).replace(",", " "), reason=reason)
    log_action("UPDATE", "cash_transfer", resource_id=x.id,
               detail="Cash box says %s GNF from account #%s did not arrive: %s" % (x.amount, x.account_id, reason[:120]))
    db.session.commit()
    flash("success|" + t["transfer.refused"])
    return redirect(back)


@expenses_bp.route("/expenses/<int:xid>/edit", methods=["GET", "POST"])
@login_required
@require_perm("expense.edit")
def edit(xid):
    expense = _get_expense_or_404(xid)
    t = get_t()
    if expense.maintenance_record_id:
        # Owned by its service record — edited there, so the two can't drift.
        flash("error|" + t["expense.err.maintenance_locked"])
        return redirect(url_for("expenses.index"))
    if expense.stock_movement_id:
        # Same arrangement for a stock receipt: it is edited on the movement.
        flash("error|" + t["expense.err.stock_locked"])
        return redirect(url_for("expenses.index"))
    if request.method == "POST":
        data, error = _read_expense_form(expense)
        if error:
            return _render_expense_form(expense, error)
        if needs_approval("expense.edit", expense.created_by, expense.created_at):
            submit_change(resource_type="expense", action="update",
                          resource_id=expense.id, fleet_id=data["fleet_id"], payload=data)
            flash("success|" + t["expense.submitted"])
            return modal_ok() if is_modal_request() else redirect(url_for("expenses.index"))
        invoice_id = data.pop(INVOICE_KEY, None)
        vehicle_ids = data.pop(SHARES_KEY, None)
        for k, val in data.items():
            setattr(expense, k, val)
        sync_vehicle_shares(expense, vehicle_ids)
        sync_account_movement(expense)
        sync_invoice_payment(expense, invoice_id)
        log_action("UPDATE", "expense", resource_id=expense.id, fleet_id=expense.fleet_id,
                   detail=f"Edited expense #{expense.id}")
        db.session.commit()
        flash("success|" + t["expense.updated"])
        return modal_ok() if is_modal_request() else redirect(url_for("expenses.index"))
    return _render_expense_form(expense)


@expenses_bp.route("/expenses/<int:xid>/delete", methods=["POST"])
@login_required
@require_perm("expense.delete")
def delete(xid):
    expense = _get_expense_or_404(xid)
    t = get_t()
    if expense.maintenance_record_id:
        flash("error|" + t["expense.err.maintenance_locked"])
        return redirect(request.referrer or url_for("expenses.index"))
    if expense.stock_movement_id:
        flash("error|" + t["expense.err.stock_locked"])
        return redirect(request.referrer or url_for("expenses.index"))
    fleet_id = expense.fleet_id
    db.session.delete(expense)
    log_action("DELETE", "expense", resource_id=xid, fleet_id=fleet_id,
               detail=f"Deleted expense #{xid}")
    db.session.commit()
    flash("success|" + t["expense.deleted"])
    return redirect(request.referrer or url_for("expenses.index"))


# ── Caisse: the printable report ─────────────────────────────────────────────

REPORT_LIMIT = 1000   # rows in one document; flagged on the page when reached


def _caisse_report(start, end, site_ids, vehicle_ids, account_ids,
                   staff_ids=(), part=None):
    """The cash book for a window: what the box held when it opened, every
    movement in date order with the balance after each, and what is left.

    Ordered oldest first — a running balance only reads forward — which is the
    opposite of the screen, where the newest line matters most.
    """
    filtered = bool(site_ids or vehicle_ids or account_ids or staff_ids)

    def cost_q():
        q = _cash_expenses()
        if site_ids:
            q = q.filter(Expense.site_id.in_(site_ids))
        if vehicle_ids:
            q = for_vehicles(q, vehicle_ids)
        if account_ids:
            q = q.filter(Expense.account_id.in_(account_ids))
        if staff_ids:
            q = q.filter(Expense.staff_id.in_(staff_ids))
        return q

    def move_q():
        q = CashMovement.query
        if account_ids:
            q = q.filter(CashMovement.account_id.in_(account_ids))
        # On paper it is one document, so a request for one site's costs drops
        # the movements rather than printing every one of them beneath a heading
        # the reader would take to mean that site.
        if site_ids or vehicle_ids or staff_ids:
            q = q.filter(db.false())
        return q

    # An opening balance only means something for the whole box. Narrowed to a
    # site or a machine the document is a list of costs, not a cash book, so it
    # starts from zero instead of quoting a figure that answers another question.
    opening = 0
    if start and not filtered and not part:
        base, since = till_opening()
        paid = db.session.query(db.func.coalesce(db.func.sum(CashMovement.amount), 0))
        dep = paid.filter(CashMovement.kind == "depot", CashMovement.date < start)
        wd = paid.filter(CashMovement.kind.in_(OUT_KINDS), CashMovement.date < start)
        sp = (db.session.query(db.func.coalesce(db.func.sum(Expense.amount), 0))
              .filter(Expense.category.notin_(SYSTEM_CATEGORIES), Expense.date < start))
        if since:
            # Before the opening day everything is in the opening figure.
            dep, wd, sp = (q.filter(m.date >= since) for q, m in ((dep, CashMovement), (wd, CashMovement), (sp, Expense)))
        opening = base + (dep.scalar() or 0) - (wd.scalar() or 0) - (sp.scalar() or 0)

    cq, mq = cost_q(), move_q()
    if start:
        cq = cq.filter(Expense.date >= start)
        mq = mq.filter(CashMovement.date >= start)
    if end:
        cq = cq.filter(Expense.date <= end)
        mq = mq.filter(CashMovement.date <= end)

    # Two lists, not one: a cost and a movement answer different questions and
    # share almost no columns, and merged they made a table where every second
    # line left half the headings meaningless. The arithmetic that joins them
    # is stated in the summary instead.
    t = get_t()
    moves = [{"date": m.date,
              "account": (m.staff.name if m.kind == "avance" and m.staff
                          else m.account.name if m.account else t["caisse.deposit"]),
              "kind": m.kind, "note": m.note, "reference": m.reference,
              "method": m.method,
              "in": m.amount if m.kind == "depot" else 0,
              "out": m.amount if m.kind in OUT_KINDS else 0,
              "from_expense": m.expense_id is not None}
             for m in mq.all()]
    costs = [{"date": x.date, "label": x.label or category_label(x.category),
              "site": x.site.name if x.site else None,
              "vehicle": x.vehicle.code if x.vehicle else None,
              "quantity": x.quantity, "description": x.description,
              "account": x.account.name if x.account else None,
              "staff": x.staff.name if x.staff else None,
              "reference": x.payment_reference,
              "method": x.payment_method, "amount": x.amount}
             for x in cq.all()]
    # One section on its own, when that is what was asked for.
    if part == "depenses":
        moves = []
    elif part == "mouvements":
        costs = []
    moves.sort(key=lambda r: r["date"])
    costs.sort(key=lambda r: r["date"])
    truncated = len(moves) + len(costs) > REPORT_LIMIT
    moves, costs = moves[:REPORT_LIMIT], costs[:REPORT_LIMIT]

    # Totals from the database over everything the filters match -- never from
    # the rows that fitted in the document. A cash book whose closing balance
    # shrinks because the period got long is worse than no cash book at all.
    def _sum_of(query, column):
        sub = query.with_entities(column.label("v")).subquery()
        return int(db.session.query(
            db.func.coalesce(db.func.sum(sub.c.v), 0)).scalar() or 0)

    total_spent = _sum_of(cq, Expense.amount)
    total_in = _sum_of(mq.filter(CashMovement.kind == "depot"), CashMovement.amount)
    total_withdrawn = _sum_of(mq.filter(CashMovement.kind.in_(OUT_KINDS)),
                              CashMovement.amount)
    return dict(
        moves=moves, costs=costs, opening=opening, filtered=filtered,
        part=part,
        total_in=total_in, total_spent=total_spent,
        total_withdrawn=total_withdrawn,
        closing=opening + total_in - total_withdrawn - total_spent,
        count=len(moves) + len(costs), truncated=truncated,
        accounts_summary=account_balances())


@expenses_bp.route("/expenses/export.print")
@login_required
@require_perm("report.export_pdf")
def export_print():
    """The cash book, laid out for the browser to print — same arrangement as
    the pointage export, and the filters come from the query string so what
    prints does not depend on what the page happens to show."""
    t = get_t()
    start, end, date_from, date_to = _period_bounds()
    site_ids, vehicle_ids, account_ids = _ids("site"), _ids("vehicle"), _ids("account")
    staff_ids = _ids("staff")
    # Either half of the book can be printed on its own; anything else is both.
    part = request.args.get("part")
    if part not in TABS:
        part = None
    section_title = t["caisse.tab_expenses"] if part == "depenses" else (
        t["caisse.tab_movements"] if part == "mouvements" else None)

    parts = []
    if start or end:
        parts.append("%s → %s" % (start or "…", end or "…"))
    for model, ids, attr in ((Site, site_ids, "name"),
                             (Vehicle, vehicle_ids, "code"),
                             (Staff, staff_ids, "name"),
                             (CashAccount, account_ids, "name")):
        names = [getattr(o, attr) for o in
                 model.query.filter(model.id.in_(ids)).all()] if ids else []
        if names:
            parts.append(", ".join(names))
    subtitle = " · ".join(parts) if parts else t.get("caisse.all_periods",
                                                    "Toutes périodes")

    return render_template(
        "caisse_print.html",
        back_url=url_for("expenses.index", **request.args.to_dict(flat=False)),
        subtitle=subtitle, section_title=section_title,
        generated=datetime.utcnow().strftime("%Y-%m-%d %H:%M"),
        **_caisse_report(start, end, site_ids, vehicle_ids, account_ids,
                         staff_ids, part))


# ── The two short lists the cashier keeps ────────────────────────────────────
#
# Kept on the Dépenses page rather than in Administration: they are hers, she
# adds a site the day a new one opens, and sending her to another screen for a
# one-line list is how a list stops being kept up to date.


# The accounts used to be kept here too. They are the company's, not the
# box's -- the same account that tops up the till wires a supplier's balance --
# so they have a page of their own now (blueprints/accounts.py), reached from
# here and from the invoices. Only the sites are the cashier's alone.
def _list_ctx(kind):
    if kind != "site":
        abort(404)
    return Site, "site"


@expenses_bp.route("/caisse/listes")
@login_required
@super_admin_required
def cash_lists():
    return render_template("cash_lists.html",
                           sites=Site.query.order_by(Site.sort_order, Site.name).all(),
                           used_sites=_site_in_use())


def _site_in_use():
    """The sites something points at -- a cost, a person, a machine, a store:
    those are archived, never deleted."""
    from models import Staff, Store, Vehicle
    used = set()
    for col in (Expense.site_id, Staff.site_id, Vehicle.site_id, Store.site_id):
        used |= {r[0] for r in db.session.query(col).filter(col.isnot(None)).distinct().all()}
    return used


def _save_list_row(model, row, kind):
    t = get_t()
    name = (request.form.get("name") or "").strip()
    if not name:
        return t.get("list.err.name_required", "Le nom est obligatoire.")
    clash = model.query.filter(db.func.lower(model.name) == name.lower())
    if row:
        clash = clash.filter(model.id != row.id)
    if clash.first():
        return t.get("list.err.name_taken", "Ce nom existe déjà.")
    creating = row is None
    if creating:
        nxt = (db.session.query(db.func.max(model.sort_order)).scalar() or 0) + 1
        row = model(sort_order=nxt)
        db.session.add(row)
    row.name = name
    if kind == "account":
        row.number = (request.form.get("number") or "").strip() or None
        # The cashier only ever makes a purse that is owed back.
        row.is_repayable = cashier_only() or request.form.get("is_repayable") is not None
        row.kind = "mobile" if request.form.get("kind") == "mobile" else "bank"
        # Its money: GNF, or USD for a dollar account. Only a company account
        # can be in dollars, and only until something has moved on it.
        cur = "USD" if request.form.get("currency") == "USD" and not row.is_repayable else "GNF"
        if not creating and row.currency != cur and _account_used(row.id):
            return t["account.err.currency_locked"]
        row.currency = cur
        # Its account on the plan: treasury for the company's own purse,
        # a tiers when the money is owed back. Only whoever keeps the
        # accounts changes it; for the others it is left as it is.
        code = row.ledger_code
        if has_perm("accounting.manage"):
            code, ok = read_code(request.form)
            if not ok:
                return t["ledger.err.unknown"]
            if code and code[0] != ("4" if row.is_repayable else "5"):
                return t["accounts.err.class"]
            row.ledger_code = code
        if not code:
            # Left empty: made on the plan, under 521 or 4621, in its name.
            db.session.flush()
            ensure_purse_account(row, current_user.id)
    db.session.flush()
    log_action("CREATE" if creating else "UPDATE", "cash_%s" % kind,
               resource_id=row.id, detail="%s %s '%s'" % (
                   "Created" if creating else "Updated", kind, row.name))
    db.session.commit()
    return None


def _render_list_form(row, kind, error=None):
    tpl = "_cash_list_form.html" if is_modal_request() else "cash_list_form.html"
    status = 422 if (error and is_modal_request()) else 200
    return render_template(tpl, row=row, kind=kind, error=error), status


@expenses_bp.route("/caisse/listes/<kind>/new", methods=["GET", "POST"])
@login_required
@super_admin_required
def cash_list_new(kind):
    model, _ = _list_ctx(kind)
    if request.method == "POST":
        error = _save_list_row(model, None, kind)
        if error:
            return _render_list_form(None, kind, error)
        flash("success|" + get_t().get("list.created", "Ajouté."))
        return modal_ok() if is_modal_request() else redirect(url_for("expenses.cash_lists"))
    return _render_list_form(None, kind)


@expenses_bp.route("/caisse/listes/<kind>/<int:row_id>/edit", methods=["GET", "POST"])
@login_required
@super_admin_required
def cash_list_edit(kind, row_id):
    model, _ = _list_ctx(kind)
    row = db.session.get(model, row_id)
    if not row:
        abort(404)
    if request.method == "POST":
        error = _save_list_row(model, row, kind)
        if error:
            return _render_list_form(row, kind, error)
        flash("success|" + get_t().get("list.updated", "Modifié."))
        return modal_ok() if is_modal_request() else redirect(url_for("expenses.cash_lists"))
    return _render_list_form(row, kind)


@expenses_bp.route("/caisse/listes/<kind>/<int:row_id>/<any(archive,reactivate,delete):what>",
                   methods=["POST"])
@login_required
@super_admin_required
def cash_list_action(kind, row_id, what):
    """Archive takes it out of the pickers and leaves its history named; delete
    is only for one nothing has ever pointed at."""
    model, _ = _list_ctx(kind)
    row = db.session.get(model, row_id)
    if not row:
        abort(404)
    t = get_t()
    if what == "delete":
        used = _site_in_use().__contains__(row.id)
        if used:
            flash("error|" + t.get("list.err.delete_blocked",
                                   "Impossible de supprimer : cet élément est "
                                   "utilisé. Archivez-le à la place."))
            return redirect(url_for("expenses.cash_lists"))
        name = row.name
        db.session.delete(row)
        log_action("DELETE", "cash_%s" % kind, resource_id=row_id,
                   detail="Deleted %s '%s'" % (kind, name))
        msg = "list.deleted"
    else:
        row.is_active = what == "reactivate"
        log_action(what.upper(), "cash_%s" % kind, resource_id=row_id,
                   detail="%s %s '%s'" % (what.title(), kind, row.name))
        msg = "list.archived" if what == "archive" else "list.reactivated"
    db.session.commit()
    flash("success|" + t.get(msg, "Fait."))
    return redirect(url_for("expenses.cash_lists"))


# ── Caisse: money in and out ─────────────────────────────────────────────────


def _read_movement_form(kind, movement=None):
    """Money in or money out of the box: when, how much, and which account it
    came from or went back to."""
    t = get_t()
    date_str = (request.form.get("date") or "").strip()
    if not date_str or not _valid_date(date_str):
        return None, t["expense.err.date_required"]

    amount = parse_amount(request.form.get("amount"))
    if amount is None or amount <= 0:
        return None, t["expense.err.amount_required"]

    method = (request.form.get("method") or "").strip()
    if method not in PAYMENT_METHODS:
        return None, t["expense.err.payment_required"]

    account_id = request.form.get("account_id", type=int) or None
    if not account_id or not CashAccount.query.filter_by(
            id=account_id, is_active=True, currency="GNF").first():
        return None, t.get("account.err.required", "Choisissez un compte.")
    # Money from a company account comes in only through Facturation's
    # sending, confirmed on "À régler". An older money-in already written
    # from one may still be corrected as it is.
    acc = db.session.get(CashAccount, account_id)
    if (kind == "depot" and not acc.is_repayable
            and not (movement is not None and movement.account_id == account_id)):
        return None, t["caisse.err.company_deposit"]

    return dict(
        kind=kind, date=date_str, amount=amount, currency="GNF", method=method,
        account_id=account_id,
        reference=(request.form.get("reference") or "").strip() or None,
        note=(request.form.get("note") or "").strip() or None,
    ), None


def _render_movement_form(movement, kind, error=None):
    tpl = "_movement_form.html" if is_modal_request() else "movement_form.html"
    status = 422 if (error and is_modal_request()) else 200
    accounts = active_accounts()
    keep = movement.account_id if movement is not None else None
    if kind == "depot" or cashier_only():
        # Only what is owed back; a company account sends through Facturation,
        # and the cashier never handles the company's accounts herself.
        accounts = [a for a in accounts if a.is_repayable or a.id == keep]
    return render_template(tpl, movement=movement, kind=kind, error=error,
                           methods=PAYMENT_METHODS, accounts=accounts,
                           today=date.today().isoformat()), status


def _movement_route(kind, movement=None):
    """Create or edit one, whichever direction — the two differ only in wording
    and in which way the balance moves."""
    t = get_t()
    if request.method == "POST":
        data, error = _read_movement_form(kind, movement)
        if error:
            return _render_movement_form(movement, kind, error)
        if movement is None:
            movement = CashMovement(created_by=current_user.id, **data)
            db.session.add(movement)
            db.session.flush()
            action, msg = "CREATE", "caisse.%s_created" % kind
        else:
            for k, v in data.items():
                setattr(movement, k, v)
            action, msg = "UPDATE", "caisse.%s_updated" % kind
        log_action(action, "cash_movement", resource_id=movement.id,
                   detail="%s %s %d GNF" % (action.title(), kind, movement.amount))
        db.session.commit()
        flash("success|" + t.get(msg, "Enregistré."))
        return modal_ok() if is_modal_request() else redirect(url_for("expenses.index"))
    return _render_movement_form(movement, kind)


def _get_movement_or_404(mid, kind=None):
    m = db.session.get(CashMovement, mid)
    if not m or (kind and m.kind != kind):
        abort(404)
    return m


@expenses_bp.route("/caisse/depots/new", methods=["GET", "POST"])
@login_required
@require_perm("expense.create")
def deposit_new():
    return _movement_route("depot")


@expenses_bp.route("/caisse/retraits/new", methods=["GET", "POST"])
@login_required
@require_perm("expense.create")
def withdrawal_new():
    return _movement_route("retrait")


@expenses_bp.route("/caisse/mouvements/<int:did>/edit", methods=["GET", "POST"])
@login_required
@require_perm("expense.edit")
def deposit_edit(did):
    m = _get_movement_or_404(did)
    if m.kind in PAY_KINDS:
        return redirect(url_for("expenses.advance_edit", aid=m.id))
    if m.kind == "salaire":
        # A salary paid is the month's net, nothing to edit: undone, or kept.
        return redirect(url_for("expenses.salaries", month=m.advance_month))
    if m.transfer_id:
        flash("error|" + get_t()["caisse.err.from_transfer"])
        return redirect(url_for("expenses.index", tab="mouvements"))
    if m.expense_id:
        # It mirrors a cost an account paid. Correcting it here would let the
        # two disagree, so the correction is made on the cost itself.
        flash("error|" + get_t()["caisse.err.from_expense"])
        return redirect(url_for("expenses.index", tab="mouvements"))
    return _movement_route(m.kind, m)


@expenses_bp.route("/caisse/mouvements/<int:did>/delete", methods=["POST"])
@login_required
@require_perm("expense.delete")
def deposit_delete(did):
    d = _get_movement_or_404(did)
    if d.transfer_id:
        flash("error|" + get_t()["caisse.err.from_transfer"])
        return redirect(url_for("expenses.index", tab="mouvements"))
    if d.expense_id:
        flash("error|" + get_t()["caisse.err.from_expense"])
        return redirect(url_for("expenses.index", tab="mouvements"))
    if d.kind in PAY_KINDS and _pay_locked(d.advance_month):
        flash("error|" + get_t()["advance.err.locked"])
        return redirect(url_for("expenses.index", tab="mouvements"))
    kind, amount = d.kind, d.amount
    db.session.delete(d)
    log_action("DELETE", "cash_movement", resource_id=did,
               detail="Deleted %s %d GNF" % (kind, amount))
    db.session.commit()
    flash("success|" + get_t().get("caisse.movement_deleted", "Mouvement supprimé."))
    return redirect(request.referrer or url_for("expenses.index"))


# ── Advances on salary ───────────────────────────────────────────────────────
#
# The cash box hands an employee part of his salary early, once RH has said
# yes (by word of mouth for now). Lent, not spent: it leaves the box like a
# withdrawal and is no cost of the company's; the month's pay takes it back
# in full (payroll.payslip, and the person's Salaire tab on the RH side).


def _pay_locked(month):
    """Whether the pay of a month (YYYY-MM) is submitted or validated: what
    it takes back can no longer change."""
    from models import PayRun
    run = PayRun.query.filter_by(month=month).first() if month else None
    return run is not None and run.locked


def _employees():
    return (Staff.query.filter(Staff.is_active.is_(True), Staff.kind == "employee")
            .order_by(Staff.last_name, Staff.first_name).all())


def _read_advance_form(kind):
    """(data, None) or (None, error) -- an advance, or a bonus (kind "prime")
    which also names its kind of bonus."""
    from payroll import active_allowances
    t = get_t()
    item_id = None
    if kind == "prime":
        item_id = request.form.get("pay_item_id", type=int)
        if item_id not in {b.id for b in active_allowances("bonus")}:
            return None, t["bonus.err.item"]
    staff_id = request.form.get("staff_id", type=int)
    person = db.session.get(Staff, staff_id) if staff_id else None
    if person is None or not person.is_employee:
        return None, t["advance.err.person"]
    day = (request.form.get("date") or "").strip()
    if not _valid_date(day):
        return None, t["expense.err.date_required"]
    amount = parse_amount(request.form.get("amount"))
    if amount is None or amount <= 0:
        return None, t["expense.err.amount_required"]
    method = request.form.get("method")
    if method not in ("cash", "mobile_money"):
        return None, t["expense.err.payment_required"]
    month = (request.form.get("advance_month") or "").strip()
    if not (len(month) == 7 and month[4] == "-" and month[:4].isdigit() and month[5:].isdigit()
            and 1 <= int(month[5:]) <= 12) or month < day[:7]:
        return None, t["advance.err.month"]
    if _pay_locked(month):
        return None, t["advance.err.locked"]
    return dict(kind=kind, staff_id=person.id, date=day, amount=amount, currency="GNF",
                method=method, advance_month=month, account_id=None, pay_item_id=item_id,
                reference=(request.form.get("reference") or "").strip()[:60] or None,
                note=(request.form.get("note") or "").strip()[:255] or None), None


def _advance_route(row, kind="avance"):
    from payroll import active_allowances
    t = get_t()
    kind = row.kind if row is not None else kind
    error = None
    if request.method == "POST":
        data, error = _read_advance_form(kind)
        # Already on a locked month's pay: it stays as that pay counted it.
        if not error and row is not None and _pay_locked(row.advance_month):
            error = t["advance.err.locked"]
        if not error:
            if row is None:
                row = CashMovement(created_by=current_user.id, **data)
                db.session.add(row)
                db.session.flush()
                action = "CREATE"
            else:
                for k, v in data.items():
                    setattr(row, k, v)
                action = "UPDATE"
            log_action(action, "cash_movement", resource_id=row.id,
                       detail="%s %d GNF to '%s' for the pay of %s" % (kind.title(), row.amount, row.staff.name, row.advance_month))
            db.session.commit()
            flash("success|" + t["advance.saved" if kind == "avance" else "bonus.saved"])
            return modal_ok() if is_modal_request() else redirect(url_for("expenses.index", tab="mouvements"))
    tpl = "_advance_form.html" if is_modal_request() else "advance_form.html"
    status = 422 if (error and is_modal_request()) else 200
    today = date.today().isoformat()
    return render_template(tpl, row=row, kind=kind, error=error, people=_employees(),
                           bonus_items=active_allowances("bonus") if kind == "prime" else [],
                           today=today, this_month=today[:7]), status


@expenses_bp.route("/caisse/avances/new", methods=["GET", "POST"])
@login_required
@require_perm("expense.create")
def advance_new():
    return _advance_route(None)


@expenses_bp.route("/caisse/primes/new", methods=["GET", "POST"])
@login_required
@require_perm("expense.create")
def bonus_new():
    return _advance_route(None, "prime")


@expenses_bp.route("/caisse/avances/<int:aid>/edit", methods=["GET", "POST"])
@login_required
@require_perm("expense.edit")
def advance_edit(aid):
    """An advance or a bonus: both are kept and corrected the same way."""
    m = _get_movement_or_404(aid)
    if m.kind not in PAY_KINDS:
        abort(404)
    return _advance_route(m)


# ── Salaries the cash box pays ───────────────────────────────────────────────
#
# Once a month's pay is validated, the people paid by Orange Money or in cash
# are paid here, one by one: each payment is the month's net leaving the box
# in his name. Like an advance it is no cost of the box -- the salary was
# counted once, when the month was validated.


@expenses_bp.route("/caisse/salaires")
@login_required
@require_perm("expense.view")
def salaries():
    from models import PayRun
    from payroll import box_lines
    from blueprints.payroll import _month_label
    runs = PayRun.query.filter_by(status="validated").order_by(PayRun.month.desc()).all()
    month = request.args.get("month")
    run = next((r for r in runs if r.month == month), None)
    if run is None:
        # The latest month with someone still to pay, else the latest.
        run = next((r for r in runs if any(x["paid"] is None for x in box_lines(r))), runs[0] if runs else None)
    rows = box_lines(run) if run else []
    return render_template("caisse_salaries.html", runs=runs, run=run, rows=rows,
                           labels={r.month: _month_label(r.month) for r in runs},
                           to_pay=sum(x["net"] for x in rows if x["paid"] is None),
                           paid=sum(x["net"] for x in rows if x["paid"] is not None),
                           today=date.today().isoformat())


@expenses_bp.route("/caisse/salaires/<month>/<int:pid>/payer", methods=["POST"])
@login_required
@require_perm("expense.create")
def salary_pay(month, pid):
    from models import PayRun
    from payroll import box_lines
    t = get_t()
    run = PayRun.query.filter_by(month=month, status="validated").first()
    row = next((x for x in box_lines(run) if x["person"].id == pid), None) if run else None
    if row is None:
        abort(404)
    day = (request.form.get("date") or "").strip() or date.today().isoformat()
    if row["paid"] is not None:
        flash("error|" + t["salary_pay.err.paid"])
    elif not _valid_date(day) or day < month + "-01":
        flash("error|" + t["expense.err.date_required"])
    else:
        how = "mobile_money" if row["who"]["pay_method"] == "mobile" else "cash"
        m = CashMovement(kind="salaire", staff_id=pid, advance_month=month, date=day, amount=row["net"],
                         currency="GNF", method=how, account_id=None, created_by=current_user.id,
                         reference=(request.form.get("reference") or "").strip()[:60] or None)
        db.session.add(m)
        db.session.flush()
        log_action("CREATE", "cash_movement", resource_id=m.id,
                   detail="Salary of %s paid to '%s': %d GNF" % (month, row["person"].name, m.amount))
        db.session.commit()
        flash("success|" + t["salary_pay.saved"] % row["person"].name)
    return redirect(url_for("expenses.salaries", month=month))
