"""Bons de commande — what the store orders from a supplier, and who signed.

The company's paper order carries the signatures of the responsable
logistique, the responsable financière, then the gérant. Here those are boxes
on a role (Administration > Rôles): a holder of a role with the box gives that
approval. An order made by someone holding the logistics box is born with the
first approval already given, and waits for the second. While no role holds
the gérant's box, finance's signature is the last one.

States: à approuver (logistique), à approuver (finance), à approuver (gérant),
approuvé, refusé.
Refusing takes a reason; a refused order is corrected and resubmitted, and
every refusal stays on it. Editing an order that already had an approval
takes the approval back -- what was signed is not what is now written. That
holds for an approved order too, while nothing of it was received or billed.

Prices are known at order time; each line may carry a discount (an amount, "Remise"), summed
at the foot. Numbers are BC-2026-001, per year of issue, given by the app.
Receiving: an approved order is received line by line, in the store's own
unit (a drum ordered per pack comes in as litres), and each quantity writes
a receipt into the store at the line's unit cost -- no expense, since the
money side of an order is the supplier's bill. Tying that bill to the order
is the next step.
"""
from datetime import date, datetime
from decimal import Decimal

from flask import (Blueprint, abort, flash, redirect, render_template,
                   request, url_for)
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError

from app import (_get_setting, current_lang, get_t, has_perm, log_action,
                 parse_amount, require_perm)
from blueprints.notifications import notify
from blueprints.stock import active_units, buying_units_for, unit_codes
from blueprints.expenses import _accessible_vehicles
from blueprints.supplier_invoices import _save_supplier, parts_suppliers
from models import (cents, times, Part, PurchaseOrder, PurchaseOrderLine, PurchaseRequest, PurchaseRequestLine,
                    Role, StockMovement, Supplier, db)

purchases_bp = Blueprint("purchases", __name__, url_prefix="/stock/commandes")

STATUSES = ("pending_logistics", "pending_finance", "pending_manager", "approved", "rejected",
            "received_partial", "received")
PENDING = ("pending_logistics", "pending_finance", "pending_manager")
PENDING_BY_ROLE = {"logistics": "pending_logistics", "finance": "pending_finance",
                   "manager": "pending_manager"}
SIGNERS = tuple(PENDING_BY_ROLE)
RECEIVABLE = ("approved", "received_partial")
PER_PAGE = 50


# ── Who signs ────────────────────────────────────────────────────────────────

def user_approves(kind):
    """Whether the current user holds the logistics or finance box on any of
    their roles. Super admins sign anything."""
    if not current_user.is_authenticated:
        return False
    if current_user.is_super_admin:
        return True
    flag = "approves_" + kind
    return any(uf.role and getattr(uf.role, flag, False) for uf in current_user.user_fleets)


def manager_signs():
    """Whether orders wait for the gérant after finance: only once an active
    role carries that box."""
    return Role.query.filter_by(approves_manager=True, is_active=True).first() is not None


def user_signs_orders():
    """Whether the current user gives any of the order's signatures."""
    return any(user_approves(k) for k in SIGNERS)


def may_read_orders():
    """The orders -- suppliers, prices -- are read with their permission;
    whoever signs them reads them too, from wherever they sign --
    Facturation, for the finance signature."""
    return has_perm("purchase_order.view") or user_signs_orders()


_may_read = may_read_orders


def _may_read_requests():
    """The requests are the store's as much as the orders' people's: whoever
    sees the stock reads its own store's."""
    return has_perm("stock.view") or may_read_orders()


def _back_to_stock():
    """Where a request or a receipt sends back someone who does not see the
    orders: the store's own page."""
    return not may_read_orders()


def _back_to(default):
    """Where to land after signing or refusing: the page the form came from
    when it says so, else `default`. Only a path inside the app."""
    nxt = request.form.get("next") or ""
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else default


def _valid_date(s):
    try:
        date.fromisoformat(s)
        return True
    except (TypeError, ValueError):
        return False


def _next_number(issue_date):
    """BC-2026-004 after BC-2026-003, per year. Read off the numbers in use;
    the unique constraint catches a tie."""
    prefix = "BC-%s-" % issue_date[:4]
    with db.session.no_autoflush:
        taken = [n[0] for n in db.session.query(PurchaseOrder.number)
                 .filter(PurchaseOrder.number.like(prefix + "%")).all()]
    highest = 0
    for n in taken:
        try:
            highest = max(highest, int(n[len(prefix):]))
        except ValueError:
            pass
    return "%s%03d" % (prefix, highest + 1)


def _may_receive(po):
    """Whether the user receives any of this order: a line landing in one of
    his stores. The head of logistics does not receive; the stores do."""
    from blueprints.stores import can_act_in
    return any(can_act_in(l.receive_store_id) for l in po.lines)


def _get_or_404(oid):
    po = db.session.get(PurchaseOrder, oid)
    if not po:
        abort(404)
    return po


def _reset_approvals(po):
    """Where a freshly written order stands: the logistics signature is given
    by itself when the writer holds that box, the finance one is always a
    click of its own."""
    po.logistics_by = po.logistics_at = None
    po.finance_by = po.finance_at = None
    po.manager_by = po.manager_at = None
    if user_approves("logistics"):
        po.logistics_by, po.logistics_at = current_user.id, datetime.utcnow()
        po.status = "pending_finance"
    else:
        po.status = "pending_logistics"


# ── The form ─────────────────────────────────────────────────────────────────

def _request_line_id(raw):
    """The request line an order line answers, when the form says so and
    it exists."""
    raw = (raw or "").strip()
    if not raw.isdigit():
        return None
    return int(raw) if db.session.get(PurchaseRequestLine, int(raw)) else None


def _read_lines(with_money=True):
    """The lines typed on an order (with prices) or a request (without).
    Returns (lines, None) or (None, error). Empty lines are skipped."""
    t = get_t()
    part_ids = request.form.getlist("part_id")
    descs = request.form.getlist("description")
    refs = request.form.getlist("reference")
    qtys = request.form.getlist("quantity")
    prices = request.form.getlist("unit_price")
    discounts = request.form.getlist("discount")
    units = request.form.getlist("unit")
    modes = request.form.getlist("mode")
    new_units = request.form.getlist("new_unit")
    line_machines = request.form.getlist("line_vehicles")
    rl_ids = request.form.getlist("request_line_id")
    machines = {v.id: v for v in _accessible_vehicles()}
    lines = []
    for i in range(max(len(descs), len(qtys), len(prices))):
        pid = (part_ids[i] if i < len(part_ids) else "").strip()
        desc = (descs[i] if i < len(descs) else "").strip()
        ref = (refs[i] if i < len(refs) else "").strip()
        qty_raw = (qtys[i] if i < len(qtys) else "").strip().replace(",", ".")
        price_raw = (prices[i] if i < len(prices) else "").strip()
        discount_raw = (discounts[i] if i < len(discounts) else "").strip()
        unit_choice = (units[i] if i < len(units) else "").strip()
        mode = (modes[i] if i < len(modes) else "new").strip() or "new"
        new_unit = (new_units[i] if i < len(new_units) else "piece").strip() or "piece"
        # The machines the line is for, as "3,7,12" kept by the form.
        vids = []
        for raw in (line_machines[i] if i < len(line_machines) else "").split(","):
            raw = raw.strip()
            if raw.isdigit() and int(raw) not in vids:
                vids.append(int(raw))
        if any(v not in machines for v in vids):
            return None, t["expense.err.vehicle_required"]
        if not (pid or desc or qty_raw or price_raw):
            continue
        part = None
        if mode == "stock":
            # "Stock" ticked: the article must be one the store knows, by id
            # from the list or by its exact name typed in.
            part = db.session.get(Part, int(pid)) if pid.isdigit() else None
            if not part and desc:
                part = Part.query.filter(db.func.lower(Part.name) == desc.lower()).first()
            if not part:
                return None, t["po.err.pick_part"] % (desc or "?")
        else:
            if not desc:
                return None, t["po.err.description"]
            if new_unit not in unit_codes():
                return None, t.get("part.err.unit", "Choisissez une unité.")
            # A name the catalogue already has is that article, not a second one.
            part = Part.query.filter(db.func.lower(Part.name) == desc.lower()).first()
        try:
            qty = float(qty_raw)
        except ValueError:
            qty = 0
        if qty <= 0:
            return None, t["po.err.quantity"]
        if with_money:
            price = parse_amount(price_raw)
            if price is None or price < 0:
                return None, t["po.err.price"]
            # The discount is an amount off the line, never more than the line.
            gross = times(qty, price)
            discount = parse_amount(discount_raw) if discount_raw else 0
            if discount is None or discount < 0 or discount > gross:
                return None, t["po.err.discount"]
        else:
            price = gross = discount = 0
        # What the line is bought in: the part's own unit, or a buying unit
        # that converts to it ("fût" for a part counting in litres). The
        # conversion is copied onto the line as it stands today.
        buy_unit, factor = None, 1.0
        if part and unit_choice and unit_choice != "stock":
            bu = next(((u, f) for u, f in buying_units_for(part.unit) if u.code == unit_choice), None)
            if not bu:
                return None, t["po.err.buy_unit"]
            buy_unit, factor = bu[0].code, float(bu[1])
        lines.append(dict(part_id=part.id if part else None,
                          description=(desc or part.name)[:160], reference=ref[:60] or None,
                          quantity=qty, buy_unit=buy_unit, factor=factor, unit_price=price, discount=discount,
                          new_unit=None if part else new_unit,
                          vehicles=[machines[v] for v in vids],
                          request_line_id=_request_line_id(rl_ids[i] if i < len(rl_ids) else ""),
                          amount=gross - discount))
    if not lines:
        return None, t["po.err.no_lines"]
    return lines, None


def _read_form(po):
    """Read the header and the lines. Returns (header, lines, None) or
    (None, None, error). Lines with nothing typed on them are skipped."""
    t = get_t()
    supplier = db.session.get(Supplier, request.form.get("supplier_id", type=int) or 0)
    if not supplier or not supplier.is_active or not supplier.provides_parts:
        return None, None, t["po.err.supplier"]
    date_str = (request.form.get("date") or "").strip() or date.today().isoformat()
    if not _valid_date(date_str):
        return None, None, t.get("client.err.date", "Date invalide.")

    lines, error = _read_lines()
    if error:
        return None, None, error
    # The store it is delivered to: only one the user works in. An order is
    # started for one's own store, never for another's.
    from blueprints.stores import store_or_default
    store = store_or_default(request.form.get("store_id", type=int), need_act=False)
    if store is None:
        return None, None, t["po.err.store"]
    header = dict(supplier_id=supplier.id, date=date_str, store_id=store.id,
                  note=(request.form.get("note") or "").strip()[:255] or None)
    # The requests the lines answer, read off the lines themselves: one
    # order may gather several. The header keeps the one request when there
    # is exactly one, for the old links; several leave it empty, the lines
    # carry the truth.
    rids = set()
    for l in lines:
        if l.get("request_line_id"):
            rl = db.session.get(PurchaseRequestLine, l["request_line_id"])
            if rl is not None:
                rids.add(rl.request_id)
    header["request_id"] = rids.pop() if len(rids) == 1 else None
    return header, lines, None


def _render_form(po, error=None, lines=None, from_requests=None):
    """`lines` is what to show: the order's own, or what was just typed."""
    if lines is None:
        lines = [dict(part_id=l.part_id, description=l.description, reference=l.reference or "",
                      quantity=l.quantity, unit_price=l.unit_price, discount=l.discount,
                      unit=l.buy_unit or "stock", new_unit=l.new_unit,
                      machines=",".join(str(v.id) for v in l.vehicles),
                      request_line_id=l.request_line_id or "",
                      mode="stock" if l.part_id else "new")
                 for l in (po.lines if po else [])]
    if request.method == "POST":
        lines = []
        for i in range(len(request.form.getlist("description"))):
            g = lambda k: (request.form.getlist(k)[i] if i < len(request.form.getlist(k)) else "")
            lines.append(dict(part_id=g("part_id"), description=g("description"), reference=g("reference"),
                              quantity=g("quantity"), unit_price=g("unit_price"), discount=g("discount"),
                              unit=g("unit"), new_unit=g("new_unit"), mode=g("mode") or "new",
                              machines=g("line_vehicles"), request_line_id=g("request_line_id")))
    t = get_t()
    reqs = from_requests or (po.linked_requests if po else [])
    if not reqs and request.method == "POST":
        rids = set()
        for raw in request.form.getlist("request_line_id"):
            if raw.strip().isdigit():
                rl = db.session.get(PurchaseRequestLine, int(raw))
                if rl is not None:
                    rids.add(rl.request_id)
        if rids:
            reqs = (PurchaseRequest.query.filter(PurchaseRequest.id.in_(rids))
                    .order_by(PurchaseRequest.id).all())
    parts_json = _parts_json()
    return render_template("purchase_order_form.html", mode="order", po=po, error=error, lines=lines,
                           req=reqs[0] if len(reqs) == 1 else None, reqs=reqs,
                           suppliers=parts_suppliers(), parts_json=parts_json,
                           units=active_units(),
                           machines=[dict(id=v.id, code=v.code) for v in _accessible_vehicles()],
                           stores=_order_stores(),
                           default_store=reqs[0].store_id if reqs and not po else _default_store(po),
                           today=date.today().isoformat())


def _parts_json():
    """The active catalogue, with each part's unit and the buying units that
    convert to it, for the line editor."""
    parts = Part.query.filter(Part.is_active.is_(True)).order_by(Part.name).all()
    from app import _unit_label
    # For each part: its own unit and the buying units that convert to it,
    # so the line's unit box offers "litre" or "fût (200 litre)".
    parts_json = [dict(id=p.id, name=p.name, unit=_unit_label(p.unit),
                       buy=[dict(code=u.code, name=u.name, factor=f)
                            for u, f in buying_units_for(p.unit)])
                  for p in parts]
    return parts_json


def _can_act(store_id):
    from blueprints.stores import can_act_in
    return store_id is None or can_act_in(store_id)


def _seen_stores():
    """The stores whose orders and requests the user sees: someone named on
    stores sees those alone; everyone else, all (None)."""
    from blueprints.stores import visible_store_ids
    return visible_store_ids()


def _stores():
    from blueprints.stores import active_stores
    return active_stores()


def _order_stores():
    """Every store: the head of logistics orders for all of them."""
    from blueprints.stores import active_stores
    return active_stores()


def _may_order():
    """Writing an order -- supplier, prices -- is the head of logistics' job
    (the logistics signer). A store asks through a request instead."""
    return user_approves("logistics")


def _may_order_for(store_id):
    """Whether the user may start or change an order delivered to this store."""
    return _may_order()


def _request_stores():
    """The stores the user may ask for: the ones he works in."""
    from blueprints.stores import acting_store_ids, active_stores
    ids = acting_store_ids()
    return [st for st in active_stores() if ids is None or st.id in ids]


def _may_request():
    """A store's people ask for articles, each for his own store."""
    from blueprints.stores import works_in_a_store
    return has_perm("stock.manage") and works_in_a_store()


def _default_store(po):
    from blueprints.stores import default_store_id
    return po.store_id if po and po.store_id else default_store_id()


def _write_lines(po, lines):
    po.lines.clear()
    for l in lines:
        po.lines.append(PurchaseOrderLine(**l))
    po.total_gross = sum((times(l["quantity"], l["unit_price"]) for l in lines), Decimal(0))
    po.total_discount = sum((cents(l["discount"] or 0) for l in lines), Decimal(0))
    po.total = po.total_gross - po.total_discount


# ── The register ─────────────────────────────────────────────────────────────

@purchases_bp.route("/")
@login_required
def index():
    if not may_read_orders():
        abort(403)
    status = request.args.get("status") or ""
    if status not in STATUSES + ("pending",):
        status = ""
    q = PurchaseOrder.query
    seen = _seen_stores()
    if seen is not None:
        q = q.filter(PurchaseOrder.store_id.in_(seen))
    base = q
    if status == "pending":
        q = q.filter(PurchaseOrder.status.in_(PENDING))
    elif status:
        q = q.filter(PurchaseOrder.status == status)
    supplier_id = request.args.get("supplier", type=int)
    if supplier_id:
        q = q.filter(PurchaseOrder.supplier_id == supplier_id)
    search = (request.args.get("q") or "").strip()
    if search:
        like = "%" + search + "%"
        q = q.join(Supplier).filter(db.or_(PurchaseOrder.number.ilike(like), Supplier.name.ilike(like),
                                           Supplier.code.ilike(like), PurchaseOrder.note.ilike(like)))
    pagination = (q.order_by(PurchaseOrder.date.desc(), PurchaseOrder.id.desc())
                  .paginate(page=request.args.get("page", 1, type=int), per_page=PER_PAGE, error_out=False))
    counts = dict(base.with_entities(PurchaseOrder.status, db.func.count(PurchaseOrder.id))
                  .group_by(PurchaseOrder.status).all())
    # What waits for the person looking: the signatures they can give.
    mine = sum(counts.get(PENDING_BY_ROLE[k], 0) for k in SIGNERS if user_approves(k))
    open_requests = [r for r in PurchaseRequest.query.filter_by(status="open").all()
                     if not r.fully_ordered and (seen is None or r.store_id in seen)]
    return render_template("purchase_orders.html", orders=pagination.items, pagination=pagination,
                           requests_todo=len(open_requests), can_request=_may_request(),
                           status=status, search=search, counts=counts, mine=mine,
                           supplier_id=supplier_id,
                           order_suppliers=(Supplier.query
                                            .filter(Supplier.id.in_(base.with_entities(PurchaseOrder.supplier_id)))
                                            .order_by(Supplier.name).all()),
                           statuses=STATUSES, can_create=_may_order(),
                           stores_count=len(_stores()),
                           parts_count=Part.query.filter(Part.is_active.is_(True)).count(),
                           orders_count=base.count())


# ── Create, edit ─────────────────────────────────────────────────────────────

@purchases_bp.route("/nouveau", methods=["GET", "POST"])
@login_required
def new():
    t = get_t()
    if not _may_order():
        abort(403)
    if request.method == "POST":
        header, lines, error = _read_form(None)
        if error:
            return _render_form(None, error)
        po = PurchaseOrder(number=_next_number(header["date"]), requested_by=current_user.id,
                           requester_name=current_user.full_name,
                           requester_phone=current_user.phone, **header)
        _write_lines(po, lines)
        _reset_approvals(po)
        db.session.add(po)
        for attempt in range(3):
            try:
                db.session.commit()
                break
            except IntegrityError:
                db.session.rollback()
                if attempt == 2:
                    abort(500)
                po.number = _next_number(header["date"])
                po = db.session.merge(po)
        log_action("CREATE", "purchase_order", resource_id=po.id,
                   detail="Order %s to %s: %d GNF" % (po.number, po.supplier.name, po.total))
        for r in po.linked_requests:
            notify(r.requested_by, "info.request_ordered",
                   url_for("purchases.request_detail", rid=r.id),
                   number=r.number, order=po.number)
        db.session.commit()
        flash("success|" + t["po.created"])
        return redirect(url_for("purchases.detail", oid=po.id))
    # One request, or several ticked on the requests' list, under one order.
    reqs = []
    for raw in request.args.getlist("demande"):
        if raw.isdigit():
            r = db.session.get(PurchaseRequest, int(raw))
            if r is not None and r.status == "open" and r not in reqs:
                reqs.append(r)
    if reqs:
        lines = []
        for r in reqs:
            lines += _lines_from_request(r)
        return _render_form(None, lines=lines, from_requests=reqs)
    return _render_form(None)


def _lines_from_request(req):
    """What is left to order on a request, as lines of a new order: the
    head of logistics adds supplier and prices, and drops what goes to
    another supplier."""
    out = []
    for l in req.lines:
        left = l.remaining_qty
        if left <= 1e-9:
            continue
        qty = left / (l.factor or 1)
        out.append(dict(part_id=l.part_id, description=l.description, reference=l.reference or "",
                        quantity="{:.10g}".format(qty), unit_price="", discount="",
                        unit=l.buy_unit or "stock", new_unit=l.new_unit,
                        machines=l.vehicle_ids or "", request_line_id=l.id,
                        mode="stock" if l.part_id else "new"))
    return out


@purchases_bp.route("/fournisseur/nouveau", methods=["GET", "POST"])
@login_required
@require_perm("stock.manage")
def supplier_new():
    """A parts supplier written down on the way to an order, without leaving
    the store: the same supplier as the bills know, minus the machines a
    lessor would tick. Saved, the new order opens with it chosen."""
    t = get_t()
    if request.method == "POST":
        error = _save_supplier(None, parts_only=True)
        if error:
            return render_template("purchase_supplier_form.html", error=error), 422
        name = (request.form.get("name") or "").strip()
        row = Supplier.query.filter(db.func.lower(Supplier.name) == name.lower()).first()
        flash("success|" + t.get("list.created", "Ajouté."))
        return redirect(url_for("purchases.new", supplier=row.id if row else None))
    return render_template("purchase_supplier_form.html", error=None)


def _shows_manager(po):
    """Whether the order has a gerant's signature line: once signed,
    or while it is still on its way and a role gives that signature. An
    order approved before the step existed keeps its two."""
    return po.manager_at is not None or (
        (po.status in PENDING or po.status == "rejected") and manager_signs())


def printable(po):
    """The sheet prints only once every signature is on it: logistics,
    finance and, where that step is set up, the gerant -- the order is
    then approved (and may be on its way in). Pending or rejected: no."""
    return po.status not in PENDING and po.status != "rejected"


def _deletable(po):
    """While nobody has fully signed it. An approved order is what the
    supplier was sent: it is not removed."""
    return po.status in PENDING or po.status == "rejected"


def _editable(po):
    """Unsigned, or approved with nothing received and no bill tied to it:
    the head of logistics may still correct it, and it goes back through
    every signature. Once the store took some in or a bill names it, it
    does not move."""
    return _deletable(po) or (po.status == "approved" and not po.invoices)


@purchases_bp.route("/<int:oid>/modifier", methods=["GET", "POST"])
@login_required
def edit(oid):
    po = _get_or_404(oid)
    t = get_t()
    if not _may_order_for(po.store_id):
        abort(403)
    if not _editable(po):
        flash("error|" + t["po.err.locked_done"])
        return redirect(url_for("purchases.detail", oid=po.id))
    was_approved = po.status == "approved"
    if request.method == "POST":
        header, lines, error = _read_form(po)
        if error:
            return _render_form(po, error)
        for k, v in header.items():
            setattr(po, k, v)
        _write_lines(po, lines)
        # What was signed is not what is now written: the signatures are
        # given again, and a refusal is answered by this new version.
        _reset_approvals(po)
        po.rejected_by = po.rejected_at = po.rejected_reason = None
        log_action("UPDATE", "purchase_order", resource_id=po.id,
                   detail="Order %s rewritten%s: %d GNF" % (po.number, " after approval" if was_approved else "",
                                                             po.total))
        db.session.commit()
        flash("success|" + t["po.updated"])
        return redirect(url_for("purchases.detail", oid=po.id))
    return _render_form(po)


# ── Requests from the stores ─────────────────────────────────────────────────
#
# A store asks for articles and quantities; it names no supplier and no
# price. The head of logistics draws one or more orders from the request,
# a supplier each, and may close what is left or refuse it outright.

REQUEST_STATES = ("waiting", "partial", "ordered", "closed", "rejected")


def _next_request_number(day):
    """DA-2026-004 after DA-2026-003, per year."""
    prefix = "DA-%s-" % day[:4]
    with db.session.no_autoflush:
        taken = [n[0] for n in db.session.query(PurchaseRequest.number)
                 .filter(PurchaseRequest.number.like(prefix + "%")).all()]
    highest = 0
    for n in taken:
        try:
            highest = max(highest, int(n[len(prefix):]))
        except ValueError:
            pass
    return "%s%03d" % (prefix, highest + 1)


def _get_request_or_404(rid):
    req = db.session.get(PurchaseRequest, rid)
    if not req:
        abort(404)
    return req


def _may_change_request(req):
    """The store's people change or withdraw their request until logistics
    has ordered anything from it."""
    if req.status != "open" or req.ordered_any:
        return False
    return current_user.is_super_admin or (_may_request() and _can_act(req.store_id))


@purchases_bp.route("/demandes")
@login_required
def requests():
    if not _may_read_requests():
        abort(403)
    state = request.args.get("state") or ""
    q = PurchaseRequest.query
    seen = _seen_stores()
    if seen is not None:
        q = q.filter(PurchaseRequest.store_id.in_(seen))
    rows = q.order_by(PurchaseRequest.date.desc(), PurchaseRequest.id.desc()).limit(300).all()
    counts = {}
    for r in rows:
        counts[r.state] = counts.get(r.state, 0) + 1
    todo = counts.get("waiting", 0) + counts.get("partial", 0)
    if state == "todo":
        rows = [r for r in rows if r.state in ("waiting", "partial")]
    elif state in REQUEST_STATES:
        rows = [r for r in rows if r.state == state]
    else:
        state = ""
    return render_template("purchase_requests.html", rows=rows, state=state, counts=counts, todo=todo,
                           states=REQUEST_STATES, can_request=_may_request(), can_order=_may_order(),
                           sees_orders=may_read_orders(),
                           orders_count=(PurchaseOrder.query if seen is None else
                                         PurchaseOrder.query.filter(PurchaseOrder.store_id.in_(seen))).count())


def _render_request_form(req, error=None, prefill=None, store_id=None, back_to=None):
    if request.method == "POST":
        lines = []
        for i in range(len(request.form.getlist("description"))):
            g = lambda k: (request.form.getlist(k)[i] if i < len(request.form.getlist(k)) else "")
            lines.append(dict(part_id=g("part_id"), description=g("description"), reference=g("reference"),
                              quantity=g("quantity"), unit=g("unit"), new_unit=g("new_unit"),
                              mode=g("mode") or "new", machines=g("line_vehicles")))
    else:
        lines = [dict(part_id=l.part_id, description=l.description, reference=l.reference or "",
                      quantity="{:.10g}".format(l.quantity), unit=l.buy_unit or "stock", new_unit=l.new_unit,
                      machines=l.vehicle_ids or "", mode="stock" if l.part_id else "new")
                 for l in (req.lines if req else [])] or (prefill or [])
    from blueprints.stores import default_store_id
    stores = _request_stores()
    if store_id not in [st.id for st in stores]:
        store_id = None
    return render_template("purchase_order_form.html", mode="request", po=None, req=req, error=error,
                           lines=lines, suppliers=[], parts_json=_parts_json(), units=active_units(),
                           machines=[dict(id=v.id, code=v.code) for v in _accessible_vehicles()],
                           stores=stores,
                           default_store=req.store_id if req else (store_id or default_store_id()),
                           back_to=back_to, today=date.today().isoformat())


def _read_request():
    """Returns (header, lines, None) or (None, None, error)."""
    t = get_t()
    from blueprints.stores import store_or_default
    store = store_or_default(request.form.get("store_id", type=int))
    if store is None:
        return None, None, t["preq.err.store"]
    day = (request.form.get("date") or "").strip() or date.today().isoformat()
    if not _valid_date(day):
        return None, None, t.get("client.err.date", "Date invalide.")
    lines, error = _read_lines(with_money=False)
    if error:
        return None, None, error
    header = dict(store_id=store.id, date=day,
                  note=(request.form.get("note") or "").strip()[:255] or None)
    return header, lines, None


def _write_request_lines(req, lines):
    req.lines.clear()
    for l in lines:
        req.lines.append(PurchaseRequestLine(
            part_id=l["part_id"], description=l["description"], reference=l["reference"],
            quantity=l["quantity"], buy_unit=l["buy_unit"], factor=l["factor"], new_unit=l["new_unit"],
            vehicle_ids=",".join(str(v.id) for v in l["vehicles"]) or None))


@purchases_bp.route("/demandes/nouvelle", methods=["GET", "POST"])
@login_required
def request_new():
    if not _may_request():
        abort(403)
    t = get_t()
    if request.method == "POST":
        header, lines, error = _read_request()
        if error:
            return _render_request_form(None, error)
        req = PurchaseRequest(number=_next_request_number(header["date"]), requested_by=current_user.id,
                              requester_name=current_user.full_name, **header)
        _write_request_lines(req, lines)
        db.session.add(req)
        for attempt in range(3):
            try:
                db.session.commit()
                break
            except IntegrityError:
                db.session.rollback()
                if attempt == 2:
                    abort(500)
                req.number = _next_request_number(header["date"])
                req = db.session.merge(req)
        log_action("CREATE", "purchase_request", resource_id=req.id,
                   detail="Request %s for %s: %d line(s)" % (req.number, req.store.name, len(req.lines)))
        db.session.commit()
        flash("success|" + t["preq.created"])
        return redirect(url_for("purchases.request_detail", rid=req.id))
    # From the stock: the articles to order there, the quantity left to type.
    store_id = request.args.get("store", type=int)
    pids = request.args.getlist("part", type=int)
    prefill = [dict(part_id=p.id, description=p.name, reference="", quantity="", unit="stock",
                    new_unit=p.unit, machines="", mode="stock")
               for p in (Part.query.filter(Part.id.in_(pids), Part.is_active.is_(True))
                         .order_by(Part.name).all() if pids else [])]
    back_to = url_for("stock.index", store=store_id) if prefill else None
    return _render_request_form(None, prefill=prefill, store_id=store_id, back_to=back_to)


@purchases_bp.route("/demandes/<int:rid>")
@login_required
def request_detail(rid):
    if not _may_read_requests():
        abort(403)
    req = _get_request_or_404(rid)
    seen = _seen_stores()
    if seen is not None and req.store_id not in seen:
        abort(403)
    from models import Vehicle
    ids = {int(x) for l in req.lines for x in (l.vehicle_ids or "").split(",") if x.isdigit()}
    vcodes = {v.id: v.code for v in Vehicle.query.filter(Vehicle.id.in_(ids)).all()} if ids else {}
    return render_template("purchase_request.html", req=req, vcodes=vcodes, sees_orders=may_read_orders(),
                           can_order=_may_order() and req.status == "open" and not req.fully_ordered,
                           can_decide=_may_order() and req.status == "open" and not req.fully_ordered,
                           can_change=_may_change_request(req))


@purchases_bp.route("/demandes/<int:rid>/modifier", methods=["GET", "POST"])
@login_required
def request_edit(rid):
    req = _get_request_or_404(rid)
    if not _may_change_request(req):
        abort(403)
    t = get_t()
    if request.method == "POST":
        header, lines, error = _read_request()
        if error:
            return _render_request_form(req, error)
        for k, v in header.items():
            setattr(req, k, v)
        _write_request_lines(req, lines)
        log_action("UPDATE", "purchase_request", resource_id=req.id, detail="Request %s rewritten" % req.number)
        db.session.commit()
        flash("success|" + t["preq.updated"])
        return redirect(url_for("purchases.request_detail", rid=req.id))
    return _render_request_form(req)


@purchases_bp.route("/demandes/<int:rid>/supprimer", methods=["POST"])
@login_required
def request_delete(rid):
    req = _get_request_or_404(rid)
    if not _may_change_request(req):
        abort(403)
    number = req.number
    db.session.delete(req)
    log_action("DELETE", "purchase_request", resource_id=rid, detail="Deleted request %s" % number)
    db.session.commit()
    flash("success|" + get_t()["preq.deleted"])
    return redirect(url_for("purchases.requests"))


@purchases_bp.route("/demandes/<int:rid>/<any(refuser,cloturer):what>", methods=["POST"])
@login_required
def request_decide(rid, what):
    """Refuse a request nothing was ordered from, or close what is left of
    one partly ordered. Either way the store is told why."""
    req = _get_request_or_404(rid)
    t = get_t()
    if not _may_order() or req.status != "open":
        abort(403)
    reason = (request.form.get("reason") or "").strip()[:255]
    if what == "refuser":
        if req.ordered_any:
            flash("error|" + t["preq.err.already_ordered"])
            return redirect(url_for("purchases.request_detail", rid=rid))
        if not reason:
            flash("error|" + t["preq.err.reason"])
            return redirect(url_for("purchases.request_detail", rid=rid))
    req.status = "rejected" if what == "refuser" else "closed"
    req.decided_by, req.decided_at, req.reason = current_user.id, datetime.utcnow(), reason or None
    notify(req.requested_by, "info.request_" + req.status,
           url_for("purchases.request_detail", rid=req.id), number=req.number)
    log_action("REJECT" if what == "refuser" else "UPDATE", "purchase_request", resource_id=req.id,
               detail="Request %s %s" % (req.number, req.status))
    db.session.commit()
    flash("success|" + t["preq." + req.status])
    return redirect(url_for("purchases.request_detail", rid=req.id))


# ── One order ────────────────────────────────────────────────────────────────

@purchases_bp.route("/<int:oid>")
@login_required
def detail(oid):
    if not _may_read():
        abort(403)
    po = _get_or_404(oid)
    # Opened from Facturation's tab: back goes there, and so does a signature.
    from_billing = request.args.get("from") == "facturation"
    back = url_for("invoicing.index", tab="commandes") if from_billing else url_for("purchases.index")
    return render_template("purchase_order.html", po=po, back=back,
                           sign_next=back if from_billing else "",
                           can_sign_logistics=po.status == "pending_logistics" and user_approves("logistics"),
                           can_sign_finance=po.status == "pending_finance" and user_approves("finance"),
                           can_sign_manager=po.status == "pending_manager" and user_approves("manager"),
                           show_manager=_shows_manager(po),
                           can_reject=po.status in PENDING and user_signs_orders(),
                           can_edit=_may_order_for(po.store_id) and _editable(po),
                           can_receive=has_perm("stock.manage") and po.status in RECEIVABLE
                                       and _may_receive(po),
                           can_delete=(current_user.is_super_admin
                                       or _may_order_for(po.store_id)) and _deletable(po))


@purchases_bp.route("/<int:oid>/approuver/<any(logistics,finance,manager):kind>", methods=["POST"])
@login_required
def approve(oid, kind):
    po = _get_or_404(oid)
    t = get_t()
    if not user_approves(kind):
        abort(403)
    if po.status != PENDING_BY_ROLE[kind]:
        flash("error|" + t["po.err.not_pending"])
        return redirect(_back_to(url_for("purchases.detail", oid=po.id)))
    now = datetime.utcnow()
    if kind == "logistics":
        po.logistics_by, po.logistics_at, po.status = current_user.id, now, "pending_finance"
    elif kind == "finance":
        po.finance_by, po.finance_at = current_user.id, now
        po.status = "pending_manager" if manager_signs() else "approved"
    else:
        po.manager_by, po.manager_at, po.status = current_user.id, now, "approved"
    log_action("APPROVE", "purchase_order", resource_id=po.id,
               detail="%s signed %s (%s)" % (current_user.full_name, po.number, kind))
    if po.status == "approved":
        notify(po.requested_by, "info.po_approved", url_for("purchases.detail", oid=po.id), number=po.number)
    db.session.commit()
    flash("success|" + t["po.approved_final" if po.status == "approved"
                         else "po.approved_step_" + po.status.split("_", 1)[1]])
    return redirect(_back_to(url_for("purchases.detail", oid=po.id)))


@purchases_bp.route("/<int:oid>/refuser", methods=["POST"])
@login_required
def reject(oid):
    po = _get_or_404(oid)
    t = get_t()
    if not user_signs_orders():
        abort(403)
    if po.status not in PENDING:
        flash("error|" + t["po.err.not_pending"])
        return redirect(_back_to(url_for("purchases.detail", oid=po.id)))
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("error|" + t["po.err.reason"])
        return redirect(url_for("purchases.detail", oid=po.id))
    po.status = "rejected"
    po.rejected_by, po.rejected_at, po.rejected_reason = current_user.id, datetime.utcnow(), reason[:255]
    po.rejections = (po.rejections or 0) + 1
    notify(po.requested_by, "info.po_rejected", url_for("purchases.detail", oid=po.id),
           number=po.number, reason=po.rejected_reason)
    log_action("REJECT", "purchase_order", resource_id=po.id,
               detail="%s refused %s: %s" % (current_user.full_name, po.number, reason[:120]))
    db.session.commit()
    flash("success|" + t["po.rejected"])
    return redirect(_back_to(url_for("purchases.detail", oid=po.id)))


@purchases_bp.route("/<int:oid>/supprimer", methods=["POST"])
@login_required
def delete(oid):
    po = _get_or_404(oid)
    t = get_t()
    if not current_user.is_super_admin and not _may_order_for(po.store_id):
        abort(403)
    if not _deletable(po):
        flash("error|" + t["po.err.locked"])
        return redirect(url_for("purchases.detail", oid=po.id))
    number = po.number
    db.session.delete(po)
    log_action("DELETE", "purchase_order", resource_id=oid, detail="Deleted order %s" % number)
    db.session.commit()
    flash("success|" + t["po.deleted"])
    return redirect(url_for("purchases.index"))


@purchases_bp.route("/<int:oid>/imprimer")
@login_required
@require_perm("stock.view")
def print_sheet(oid):
    """The order as a sheet, after the company's own: header, submitted by,
    the supplier, the lines with their discount, and the signature blocks
    naming who signed and when."""
    if not _may_read():
        abort(403)
    po = _get_or_404(oid)
    if not printable(po):
        flash("error|" + get_t()["po.err.not_printable"])
        return redirect(url_for("purchases.detail", oid=po.id))
    from blueprints.invoicing import invoice_settings
    return render_template("purchase_order_print.html", po=po, co=invoice_settings(),
                           show_manager=_shows_manager(po),
                           currency=_get_setting("currency", "GNF"))


# ── Receiving ────────────────────────────────────────────────────────────────

@purchases_bp.route("/<int:oid>/reception", methods=["GET", "POST"])
@login_required
@require_perm("stock.manage")
def receive(oid):
    """What arrived, line by line, in the store's own unit: a drum ordered
    as "1 fût" comes in as 200 litres, at the litre price the line works out
    to. Each quantity typed writes a receipt into the store on its own. No
    expense is written: the money side of an order is the supplier's bill.
    A line with no catalogue part enters no stock; it is only ticked off."""
    po = _get_or_404(oid)
    t = get_t()
    # Who does not see the orders comes from, and goes back to, the store.
    back = url_for("stock.receipts") if _back_to_stock() else url_for("purchases.detail", oid=po.id)
    if po.status not in RECEIVABLE:
        flash("error|" + t["po.err.not_receivable"])
        return redirect(back)
    # Each line lands in the store whose request asked for it (the order's
    # own store otherwise), and only that store's people see and receive it:
    # an order gathering several stores' requests is received by each store
    # for its part alone.
    from blueprints.stores import can_act_in, default_store_id
    if po.store_id is None:
        po.store_id = default_store_id()
    mine = [l for l in po.lines if can_act_in(l.receive_store_id)]
    if not mine:
        flash("error|" + t["po.err.other_store"] % (po.store.name if po.store else ""))
        return redirect(back)
    one = {l.receive_store_id for l in mine}
    recv_store = mine[0].receive_store if len(one) == 1 else None
    if request.method == "POST":
        date_str = (request.form.get("date") or "").strip() or date.today().isoformat()
        if not _valid_date(date_str):
            return render_template("purchase_order_receive.html", po=po, error=t.get("client.err.date", "Date invalide."),
                                   today=date.today().isoformat(), back=back, sees_orders=may_read_orders(),
                           lines=mine, recv_store=recv_store)
        written = 0
        for line in mine:
            raw = (request.form.get("recv_%d" % line.id) or "").strip().replace(",", ".")
            if not raw:
                continue
            try:
                qty = float(raw)
            except ValueError:
                qty = -1
            if qty < 0 or qty > line.remaining_qty + 1e-9:
                return render_template("purchase_order_receive.html", po=po, error=t["po.err.receive_qty"],
                                       today=date.today().isoformat(), back=back, sees_orders=may_read_orders(),
                           lines=mine, recv_store=recv_store)
            if qty == 0:
                continue
            if not line.part_id and not request.form.get("skip_%d" % line.id):
                # A new-article line becomes a catalogue part now, in the unit
                # the order gave it, so what arrives is counted; a part of that
                # name already there is simply used.
                unit = line.new_unit if line.new_unit in unit_codes() else "piece"
                part = Part.query.filter(db.func.lower(Part.name) == line.description.lower()).first()
                if not part:
                    part = Part(name=line.description[:120], unit=unit, created_by=current_user.id)
                    db.session.add(part)
                    db.session.flush()
                line.part_id = part.id
            if line.part_id:
                db.session.add(StockMovement(
                    part_id=line.part_id, kind="entree", date=date_str, quantity=qty,
                    store_id=line.receive_store_id,
                    unit_price=line.stock_unit_price, supplier=po.supplier.name,
                    note=po.number, purchase_line_id=line.id, created_by=current_user.id))
            line.received_qty = (line.received_qty or 0) + qty
            written += 1
        if not written:
            return render_template("purchase_order_receive.html", po=po, error=t["po.err.receive_none"],
                                   today=date.today().isoformat(), back=back, sees_orders=may_read_orders(),
                           lines=mine, recv_store=recv_store)
        po.status = "received" if all(l.remaining_qty <= 1e-9 for l in po.lines) else "received_partial"
        log_action("RECEIVE", "purchase_order", resource_id=po.id,
                   detail="%s: %d line(s) received, now %s" % (po.number, written, po.status))
        db.session.commit()
        flash("success|" + (t["po.received_all"] if po.status == "received" else t["po.received_part"]))
        return redirect(back)
    return render_template("purchase_order_receive.html", po=po, error=None, today=date.today().isoformat(),
                           back=back, sees_orders=may_read_orders(),
                           lines=mine, recv_store=recv_store)
