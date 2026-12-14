"""Maintenance blueprint — rules, records and the alert centre.

- Rules (config): recurring km / hours / time triggers, targeting a vehicle,
  category, fleet or all vehicles. Permission-gated, not approval-routed.
- Records (operational): a service that actually happened; logging one against
  a rule resets that rule's counter and resolves its open alert. Approval/grace
  routed like other operational data.
- Alerts: the open/snoozed queue produced by the engine, with snooze / resolve
  / dismiss. The alert centre lazily re-evaluates rules on load (stand-in for a
  nightly cron, which is deferred).
"""
from datetime import datetime, timedelta

from flask import (Blueprint, abort, flash, redirect, render_template,
                   request, url_for)
from flask_login import current_user, login_required

import maintenance_engine
from app import (current_user_categories, current_user_fleet_ids, get_t,
                 is_modal_request, log_action, modal_ok, needs_approval, parse_amount,
                 require_perm, scoped, slugify, submit_change, with_current_fleet)
from blueprints.expenses import MAINTENANCE_CATEGORY
from models import (Alert, Expense, Fleet, MaintenanceRecord, MaintenanceRecordType, MaintenanceRule,
                    Operator, Part, ServicePartPurchase, ServiceType, Staff, StockMovement,
                    Supplier, Vehicle, VehicleCategory, db)

maintenance_bp = Blueprint("maintenance", __name__)

# "time_recurring" (calendar-based) is hidden from the form for now — the engine
# still evaluates any rule already saved with that type.
RULE_TYPES = ["km_recurring", "hours_recurring", "trips_recurring"]
SEVERITIES = ["info", "warning", "critical"]
SNOOZE_DAYS = 7
PER_PAGE = 50    # rows on one screen


# ── Shared helpers ───────────────────────────────────────────────────────────


def active_service_types(keep=None):
    """The kinds of service a record or a rule may be given: the active
    ones, plus `keep` (the code a row already has) even if it has been
    archived since, so editing does not silently change it."""
    rows = (ServiceType.query.filter(ServiceType.is_active.is_(True))
            .order_by(ServiceType.sort_order, ServiceType.name).all())
    if keep and keep not in {r.code for r in rows}:
        kept = ServiceType.query.filter_by(code=keep).first()
        if kept:
            rows.append(kept)
    return rows


def service_type_codes():
    return {s.code for s in ServiceType.query.all()}


def _accessible_fleets():
    fids = current_user_fleet_ids()
    # Archived fleets drop out of the pickers (no new data on a mothballed
    # fleet); existing data stays visible, scoped by current_user_fleet_ids.
    q = Fleet.query.filter(Fleet.is_active.is_(True)).order_by(Fleet.name)
    if fids is not None:
        q = q.filter(Fleet.id.in_(fids))
    return q.all()


def _accessible_vehicles():
    fids = current_user_fleet_ids()
    q = Vehicle.query
    if fids is not None:
        q = q.filter(Vehicle.fleet_id.in_(fids))
    return q.order_by(Vehicle.code).all()


def _accessible_operators():
    return Operator.active_query(current_user_fleet_ids()).all()


def _accessible_categories():
    codes = current_user_categories()  # None = super admin
    q = VehicleCategory.query.order_by(VehicleCategory.sort_order)
    if codes is not None:
        q = q.filter(VehicleCategory.code.in_(codes))
    return q.all()


def _num(raw, cast):
    raw = (raw or "").strip().replace(",", ".")
    if not raw:
        return None, False
    try:
        return cast(raw), False
    except (TypeError, ValueError):
        return None, True


def _valid_date(s):
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except ValueError:
        return False


# ── Rules ────────────────────────────────────────────────────────────────────


def _rule_accessible(rule):
    fids = current_user_fleet_ids()
    if fids is None:
        return True
    if rule.all_vehicles:
        return True
    if rule.fleet_id and rule.fleet_id in fids:
        return True
    if rule.vehicle_id:
        v = db.session.get(Vehicle, rule.vehicle_id)
        return bool(v and v.fleet_id in fids)
    if rule.category_id:
        codes = current_user_categories() or []
        c = db.session.get(VehicleCategory, rule.category_id)
        return bool(c and c.code in codes)
    return False


def _rule_target_value(rule):
    if rule.all_vehicles:
        return "all"
    if rule.fleet_id:
        return f"fleet:{rule.fleet_id}"
    if rule.category_id:
        return f"category:{rule.category_id}"
    if rule.vehicle_id:
        return f"vehicle:{rule.vehicle_id}"
    return "all"


def _parse_target(raw):
    base = dict(all_vehicles=False, fleet_id=None, category_id=None, vehicle_id=None)
    fids = current_user_fleet_ids()
    if raw == "all":
        base["all_vehicles"] = True
        return base
    if ":" in raw:
        kind, sid = raw.split(":", 1)
        if not sid.isdigit():
            return None
        sid = int(sid)
        if kind == "fleet":
            if fids is not None and sid not in fids:
                return None
            base["fleet_id"] = sid
            return base
        if kind == "category":
            codes = current_user_categories()
            c = db.session.get(VehicleCategory, sid)
            if not c or (codes is not None and c.code not in codes):
                return None
            base["category_id"] = sid
            return base
        if kind == "vehicle":
            v = db.session.get(Vehicle, sid)
            if not v or (fids is not None and v.fleet_id not in fids):
                return None
            base["vehicle_id"] = sid
            return base
    return None


def _read_rule_form(rule):
    t = get_t()
    name = (request.form.get("name") or "").strip()
    rtype = (request.form.get("type") or "").strip()
    severity = (request.form.get("severity") or "warning").strip()

    service_type = (request.form.get("service_type") or "").strip()

    if not name:
        return None, t["maint.err.name_required"]
    if rtype not in RULE_TYPES:
        return None, t["maint.err.type_required"]
    if service_type not in service_type_codes():
        return None, t["maint.err.service_type_required"]
    if severity not in SEVERITIES:
        severity = "warning"

    interval, e1 = _num(request.form.get("interval"), lambda s: int(round(float(s))))
    if e1 or not interval or interval <= 0:
        return None, t["maint.err.interval_required"]
    warn, e2 = _num(request.form.get("advance_warning"), lambda s: int(round(float(s))))
    if e2:
        return None, t["maint.err.bad_number"]

    target = _parse_target(request.form.get("target") or "all")
    if target is None:
        return None, t["maint.err.target"]

    # A trips/hours rule must match the tracking of a category- or vehicle-scoped
    # target (fleet/all targets span mixed tracking — the engine filters those
    # per vehicle).
    allowed = maintenance_engine.RULE_TRACKING.get(rtype)
    if allowed:
        track = None
        if target["category_id"]:
            c = db.session.get(VehicleCategory, target["category_id"])
            track = c.tracking if c else None
        elif target["vehicle_id"]:
            v = db.session.get(Vehicle, target["vehicle_id"])
            track = v.category.tracking if v and v.category else None
        if track is not None and track not in allowed:
            return None, t["maint.err.tracking_mismatch"]

    data = dict(
        name=name, type=rtype, service_type=service_type, interval=interval,
        advance_warning=warn, severity=severity,
        is_active=request.form.get("is_active") is not None,
        **target,
    )
    return data, None


def _rule_form_ctx(rule):
    return {
        "rule_types": RULE_TYPES,
        "record_types": [s.code for s in active_service_types(rule.service_type if rule else None)],
        "severities": SEVERITIES,
        "fleets": with_current_fleet(_accessible_fleets(), rule.fleet if rule else None),
        "categories": _accessible_categories(),
        "vehicles": _accessible_vehicles(),
        "form_active": (request.form.get("is_active") is not None)
        if request.method == "POST" else (rule.is_active if rule else True),
        # A rule opened from a machine's page is aimed at that machine.
        "target_value": (request.form.get("target")
                         or (_rule_target_value(rule) if rule
                             else ("vehicle:%d" % request.args.get("vehicle_id", type=int)
                                   if request.args.get("vehicle_id", type=int) else "all"))),
    }


def _render_rule_form(rule, error=None):
    tpl = "_rule_form.html" if is_modal_request() else "rule_form.html"
    status = 422 if (error and is_modal_request()) else 200
    return render_template(tpl, rule=rule, error=error, **_rule_form_ctx(rule)), status


def _get_rule_or_404(rid):
    r = db.session.get(MaintenanceRule, rid)
    if not r:
        abort(404)
    if not _rule_accessible(r):
        abort(403)
    return r


@maintenance_bp.route("/maintenance/rules")
@login_required
@require_perm("maintenance_rule.view")
def rules():
    rows = [r for r in MaintenanceRule.query.order_by(MaintenanceRule.name).all()
            if _rule_accessible(r)]
    return render_template("maintenance_rules.html", rules=rows,
                           target_label=_target_label)


@maintenance_bp.route("/maintenance/rules/new", methods=["GET", "POST"])
@login_required
@require_perm("maintenance_rule.create")
def rule_new():
    t = get_t()
    if request.method == "POST":
        data, error = _read_rule_form(None)
        if error:
            return _render_rule_form(None, error)
        r = MaintenanceRule(created_by=current_user.id, **data)
        db.session.add(r)
        db.session.flush()
        log_action("CREATE", "maintenance_rule", resource_id=r.id,
                   detail=f"Created rule '{r.name}'")
        db.session.commit()
        flash("success|" + t["maint.rule_created"])
        return modal_ok() if is_modal_request() else redirect(url_for("maintenance.rules"))
    return _render_rule_form(None)


@maintenance_bp.route("/maintenance/rules/<int:rid>/edit", methods=["GET", "POST"])
@login_required
@require_perm("maintenance_rule.edit")
def rule_edit(rid):
    rule = _get_rule_or_404(rid)
    t = get_t()
    if request.method == "POST":
        data, error = _read_rule_form(rule)
        if error:
            return _render_rule_form(rule, error)
        for k, v in data.items():
            setattr(rule, k, v)
        log_action("UPDATE", "maintenance_rule", resource_id=rule.id,
                   detail=f"Updated rule '{rule.name}'")
        db.session.commit()
        flash("success|" + t["maint.rule_updated"])
        return modal_ok() if is_modal_request() else redirect(url_for("maintenance.rules"))
    return _render_rule_form(rule)


@maintenance_bp.route("/maintenance/rules/<int:rid>/delete", methods=["POST"])
@login_required
@require_perm("maintenance_rule.delete")
def rule_delete(rid):
    rule = _get_rule_or_404(rid)
    t = get_t()
    name = rule.name
    Alert.query.filter_by(rule_id=rid).delete()
    db.session.delete(rule)
    log_action("DELETE", "maintenance_rule", resource_id=rid, detail=f"Deleted rule '{name}'")
    db.session.commit()
    flash("success|" + t["maint.rule_deleted"])
    return redirect(url_for("maintenance.rules"))


def _target_label(rule):
    t = get_t()
    if rule.all_vehicles:
        return t["maint.target.all"]
    if rule.fleet_id:
        f = db.session.get(Fleet, rule.fleet_id)
        return f"{t['maint.target.fleet']}: {f.name}" if f else "—"
    if rule.category_id:
        c = db.session.get(VehicleCategory, rule.category_id)
        return f"{t['maint.target.category']}: {c.label}" if c else "—"
    if rule.vehicle_id:
        v = db.session.get(Vehicle, rule.vehicle_id)
        return f"{t['maint.target.vehicle']}: {v.code}" if v else "—"
    return "—"


# ── Records ──────────────────────────────────────────────────────────────────


def _scoped_records():
    q = MaintenanceRecord.query.join(Vehicle, MaintenanceRecord.vehicle_id == Vehicle.id)
    fids = current_user_fleet_ids()
    if fids is not None:
        q = q.filter(Vehicle.fleet_id.in_(fids))
    return q


def _get_record_or_404(mid):
    r = db.session.get(MaintenanceRecord, mid)
    if not r:
        abort(404)
    fids = current_user_fleet_ids()
    if fids is not None and r.vehicle.fleet_id not in fids:
        abort(403)
    return r


def _ticked_types():
    """The kinds of service ticked on the form, known ones only, in order."""
    codes = service_type_codes()
    out = []
    for c in request.form.getlist("types"):
        c = (c or "").strip()
        if c in codes and c not in out:
            out.append(c)
    return out


def _read_record_form(record):
    t = get_t()
    vehicle_id = request.form.get("vehicle_id", type=int)
    types = _ticked_types()
    date_str = (request.form.get("date") or "").strip()

    if not vehicle_id:
        return None, t["maint.err.vehicle_required"]
    vehicle = db.session.get(Vehicle, vehicle_id)
    if not vehicle:
        return None, t["maint.err.vehicle_required"]
    fids = current_user_fleet_ids()
    if fids is not None and vehicle.fleet_id not in fids:
        return None, t["error.forbidden"]
    if not types:
        return None, t["maint.err.rtype_required"]
    if not date_str or not _valid_date(date_str):
        return None, t["maint.err.date_required"]
    # A part the cashier has already paid or refused stays on the service, so
    # the service it went to cannot be unticked.
    for p in (record.purchases if record else []):
        if p.state != "pending" and (p.service_type or record.type) not in types:
            return None, t["maint.err.type_has_paid_part"] % service_type_label_of(p.service_type or record.type)

    parts, e4 = _read_part_lines(record, types)
    if e4:
        return None, e4
    bought, e5 = _read_bought_lines(types)
    if e5:
        return None, e5

    rule_id = request.form.get("rule_id", type=int) or None
    from blueprints.staff import driver_from_form
    driver_id, driver_name = driver_from_form(request.form.get("operator"))
    data = dict(
        vehicle_id=vehicle_id, rule_id=rule_id, type=types[0], types=types, date=date_str,
        operator=driver_name, driver_id=driver_id,
        supplier=(request.form.get("supplier") or "").strip() or None,
        description=(request.form.get("description") or "").strip() or None,
        # No money is typed on a service any more; the keys stay in the payload
        # so an approval written before this still replays.
        cost=None, payment_method=None, payment_reference=None,
        parts=parts, bought=bought,
    )
    return data, None


def _read_bought_lines(types):
    """The parts the store did not have, bought outside: what, how many,
    from whom, how much, and for which of the services ticked. Parallel
    lists; a blank row is the norm, and a row under a service unticked is
    dropped with it. Each line comes back with the id it already has on the
    record, if any, so a pending request edited keeps its place and a
    settled one is left alone."""
    t = get_t()
    kinds = request.form.getlist("buy_type")
    ids = request.form.getlist("buy_id")
    descs = request.form.getlist("buy_desc")
    qtys = request.form.getlist("buy_qty")
    sups = request.form.getlist("buy_supplier")
    amts = request.form.getlist("buy_amount")
    out = []
    for i, desc in enumerate(descs):
        desc = (desc or "").strip()[:160]
        raw_amt = (amts[i] if i < len(amts) else "").strip()
        kind = (kinds[i] if i < len(kinds) else "").strip() or types[0]
        if (not desc and not raw_amt) or kind not in types:
            continue
        if not desc:
            return None, t["maint.err.bought_desc"]
        try:
            amount = parse_amount(raw_amt)
            if amount is None:
                raise ValueError
        except (TypeError, ValueError):
            amount = 0
        if amount <= 0:
            return None, t["maint.err.bought_amount"]
        try:
            qty = float((qtys[i] if i < len(qtys) else "") or 1)
        except ValueError:
            qty = 0
        if qty <= 0:
            return None, t["maint.err.bought_qty"]
        rid = (ids[i] if i < len(ids) else "").strip()
        out.append(dict(id=int(rid) if rid.isdigit() else None, service_type=kind, description=desc, quantity=qty,
                        supplier=((sups[i] if i < len(sups) else "").strip()[:120] or None), amount=amount))
    return out, None


def sync_bought_parts(record, lines):
    """Keep the record's purchase requests in step with the form: a pending
    one edited keeps its id, a new one is a fresh request, a pending one
    gone from the form is dropped. A settled or refused one is never
    touched from here; it is the cashier's."""
    existing = {p.id: p for p in record.purchases}
    seen = set()
    for line in lines:
        row = existing.get(line["id"]) if line["id"] else None
        if row is not None and row.state != "pending":
            seen.add(row.id)
            continue
        if row is None:
            row = ServicePartPurchase(record_id=record.id, requested_by=getattr(current_user, "id", None))
            db.session.add(row)
        # A request parked before a service could have several has no type: the record's.
        row.service_type = line.get("service_type") or record.type
        for k in ("description", "quantity", "supplier", "amount"):
            setattr(row, k, line[k])
        db.session.flush()
        seen.add(row.id)
    for pid, row in existing.items():
        if pid not in seen and row.state == "pending":
            db.session.delete(row)


def _record_store_id(record):
    """The store a service's parts came out of, as recorded."""
    if record is None:
        return None
    return next((m.store_id for m in record.part_movements if m.kind == "sortie" and m.store_id), None)


def _read_part_lines(record, types):
    """Read the "parts used" rows off the form: three parallel lists (the
    service the row sits under, the part, the quantity), one blank row being
    the norm rather than the exception. A row under a service unticked goes
    with it. Quantities for the same part under the same service are added
    up, so each service ends with one movement per part.
    Returns (lines, error) where lines is
    [{"service_type": str, "part_id": int, "quantity": float, "store_id": int}].
    """
    t = get_t()
    kinds = request.form.getlist("part_type")
    ids = request.form.getlist("part_id")
    qtys = request.form.getlist("part_qty")
    merged = {}
    order = []
    for i, (raw_id, raw_qty) in enumerate(zip(ids, qtys)):
        kind = (kinds[i] if i < len(kinds) else "").strip() or types[0]
        if not (raw_id or "").strip() or kind not in types:
            continue
        try:
            pid = int(raw_id)
        except ValueError:
            return None, t.get("mv.err.part", "Choisissez un article actif.")
        part = db.session.get(Part, pid)
        if not part:
            return None, t.get("mv.err.part", "Choisissez un article actif.")
        try:
            qty = float((raw_qty or "").replace(",", "."))
        except ValueError:
            return None, t.get("mv.err.quantity", "Quantité invalide.")
        if qty <= 0:
            return None, t.get("mv.err.quantity", "Quantité invalide.")
        key = (kind, pid)
        if key not in merged:
            order.append(key)
        merged[key] = merged.get(key, 0.0) + qty
    # The store the parts come out of: one the user works in, or the one the
    # service already took them from.
    store_id = None
    if order:
        from blueprints.stores import default_store_id, store_or_default
        raw = request.form.get("parts_store_id", type=int)
        st = store_or_default(raw)
        if st is None and raw and raw == _record_store_id(record):
            store_id = raw
        elif st is not None:
            store_id = st.id
        elif raw:
            return None, t["maint.err.store"]
        else:
            store_id = _record_store_id(record) or default_store_id()
            if store_id is None:
                return None, t["maint.err.store"]
    return [{"service_type": kind, "part_id": pid, "quantity": merged[(kind, pid)], "store_id": store_id}
            for kind, pid in order], None


# Keys in the form payload that belong to the ledger row, not the service record.
MONEY_KEYS = ("cost", "payment_method", "payment_reference")
# … and the parts used, which belong to the store.
PARTS_KEY = "parts"


def split_money(data):
    """Pop the ledger fields out of a record payload. Returns (data, money)."""
    return data, {k: data.pop(k, None) for k in MONEY_KEYS}


def split_parts(data):
    """Pop the parts lines out of a record payload. Returns (data, lines)."""
    return data, data.pop(PARTS_KEY, None) or []


def _maybe_back_in_service(vehicle, rec):
    """A service on a machine that was down puts it back en service as of
    the service's date, when the form said so (its default)."""
    if vehicle.status != "active" and request.form.get("back_in_service"):
        from blueprints.vehicles import set_status
        set_status(vehicle, "active", rec.date,
                   get_t()["maint.back_note"] % ", ".join(service_type_label_of(c) for c in rec.types),
                   current_user.id)


def service_type_label_of(code):
    from app import _service_type_label
    return _service_type_label(code)


def split_bought(data):
    """Pop the bought-outside lines out of a record payload."""
    return data, data.pop("bought", None) or []


TYPES_KEY = "types"


def split_types(data):
    """Pop the services ticked out of a record payload; one parked before a
    visit could have several carries only its `type`."""
    types = data.pop(TYPES_KEY, None)
    return data, types or [data["type"]]


def sync_service_expense(record, money):
    """Mirror a service's cost into the money ledger as its single 'entretien'
    row. Nothing is typed on a service now, so this only still serves the
    rows of before: a record that had a cost keeps it, and an old approval
    that carries one still writes it."""
    cost = money.get("cost")
    existing = record.expense
    if cost is None:
        return
    fields = dict(
        vehicle_id=record.vehicle_id,
        fleet_id=record.vehicle.fleet_id if record.vehicle else None,
        category=MAINTENANCE_CATEGORY,
        date=record.date,
        amount=cost,
        currency="GNF",
        payment_method=money.get("payment_method"),
        payment_reference=money.get("payment_reference"),
        operator=record.operator_text,
        driver_id=record.driver_id,
        supplier=record.supplier,
        description=record.description,
    )
    if existing:
        for k, v in fields.items():
            setattr(existing, k, v)
    else:
        db.session.add(Expense(maintenance_record_id=record.id,
                               created_by=getattr(current_user, "id", None), **fields))


def sync_record_parts(record, lines):
    """Mirror the parts used into the store as this service's sortie movements.

    A line that is already there keeps the value frozen when it left the shelf —
    only its quantity moves — so editing a service never re-prices what it
    already consumed. A new line is valued at the weighted average as of the
    service date. A line that disappeared is deleted, which puts the parts back
    on the shelf and drops that much off the vehicle's cost.

    These movements carry no money of their own: the parts were paid for when
    they were received. They only say which machine, and which of its
    services, the cost was for.
    """
    existing = {(m.service_type or record.type, m.part_id): m
                for m in record.part_movements if m.kind == "sortie"}
    for line in lines:
        pid = line["part_id"]
        # A line parked before a service could have several has no type: the record's.
        kind = line.get("service_type") or record.type
        mv = existing.pop((kind, pid), None)
        if mv:
            mv.service_type = kind
            mv.quantity = line["quantity"]
            mv.date = record.date
            if line.get("store_id"):
                mv.store_id = line["store_id"]
            continue
        part = db.session.get(Part, pid)
        if not part:
            continue
        # At the prices of the store it came out of; one that never priced
        # it falls back on what it cost anywhere.
        sid = line.get("store_id")
        value = part.average_cost_as_of(record.date, sid) if sid else None
        if value is None:
            value = part.average_cost_as_of(record.date)
        db.session.add(StockMovement(
            part_id=pid, kind="sortie", date=record.date, store_id=sid,
            service_type=kind, quantity=line["quantity"],
            unit_value=value,
            maintenance_record_id=record.id,
            created_by=getattr(current_user, "id", None)))
    for mv in existing.values():
        db.session.delete(mv)


def short_parts(record, lines):
    """Parts whose shelf would go under zero once these lines are applied.
    Warned about, never blocked: the part was fitted this morning and the
    receipt may well be logged this afternoon.

    Returns [(part, remaining)] — remaining is negative.
    """
    already = {}
    for m in (record.part_movements if record else []):
        if m.kind == "sortie":
            already[(m.part_id, m.store_id)] = already.get((m.part_id, m.store_id), 0.0) + m.quantity
    # The same part may go to two of the services: the shelf gives both.
    wanted = {}
    for line in lines:
        key = (line["part_id"], line.get("store_id"))
        wanted[key] = wanted.get(key, 0.0) + line["quantity"]
    out = []
    for (pid, sid), qty in wanted.items():
        part = db.session.get(Part, pid)
        if not part:
            continue
        # Add back what this service already took from that store, so an edit
        # compares against the shelf as it stands without it.
        here = part.quantity_in(sid) if sid else part.quantity
        available = here + already.get((part.id, sid), 0.0)
        remaining = available - qty
        if remaining < 0:
            out.append((part, remaining))
    return out


def _flash_short_parts(short):
    """Tell the user the shelf went under zero, without standing in their way.
    Worded as a stock figure to put right, not as a reproach."""
    if not short:
        return
    t = get_t()
    names = ", ".join(f"{p.name} ({rem:,.10g})" for p, rem in short)
    flash("warning|" + t.get(
        "maint.parts_short",
        "Stock insuffisant, la saisie est conservée : %(names)s. "
        "Enregistrez la réception pour remettre le compte à jour.")
        % {"names": names})


def _parts_store_ctx(record):
    """The stores a service may take parts from, the one it starts on, and
    what each part holds in each, for the list to show as the store changes."""
    from blueprints.stores import acting_store_ids, active_stores, default_store_id
    ids = acting_store_ids()
    current = _record_store_id(record)
    stores = [st for st in active_stores() if ids is None or st.id in ids or st.id == current]
    sel = request.form.get("parts_store_id", type=int) or current or default_store_id()
    parts = Part.query.filter(Part.is_active.is_(True)).all()
    held = {p.id: {str(k): v for k, v in p.quantities.items()} for p in parts}
    return dict(parts_stores=stores, parts_store=sel, parts_held=held)


def _record_form_ctx(record):
    preset_rule = request.args.get("rule_id", type=int)
    preset_type = None
    if preset_rule:
        r = db.session.get(MaintenanceRule, preset_rule)
        if r and r.service_type:
            preset_type = r.service_type
    # The services ticked: the ones submitted on a rejected form, else the
    # record's, else the one the rule being serviced schedules.
    if request.method == "POST":
        ticked = _ticked_types()
    elif record:
        ticked = record.types
    else:
        ticked = [preset_type] if preset_type else []
    first = record.type if record else None
    # Re-render the parts rows the user submitted, so a rejected form doesn't
    # lose them; otherwise the ones already on the record. Each row says the
    # service it sits under.
    if request.method == "POST":
        kinds = request.form.getlist("part_type")
        part_rows = [((kinds[n] if n < len(kinds) else ""), pid, qty)
                     for n, (pid, qty) in enumerate(zip(request.form.getlist("part_id"),
                                                        request.form.getlist("part_qty")))
                     if (pid or "").strip()]
    elif record:
        part_rows = [(m.service_type or first, str(m.part_id), f"{m.quantity:.10g}")
                     for m in record.part_movements if m.kind == "sortie"]
    else:
        part_rows = []
    # The parts bought outside, likewise: the rows submitted on a rejected
    # form, else the record's; a settled or refused one always as recorded.
    fixed = {p.id: p for p in (record.purchases if record else []) if p.state != "pending"}
    def _row(p):
        return dict(id=p.id, service_type=p.service_type or first, description=p.description,
                    quantity=p.quantity, supplier=p.supplier or "", amount=p.amount, state=p.state)
    if request.method == "POST":
        bought_rows = []
        for k, i, d, q, s, a in zip(request.form.getlist("buy_type"), request.form.getlist("buy_id"),
                                    request.form.getlist("buy_desc"), request.form.getlist("buy_qty"),
                                    request.form.getlist("buy_supplier"), request.form.getlist("buy_amount")):
            if (i or "").isdigit() and int(i) in fixed:
                bought_rows.append(_row(fixed[int(i)]))
            elif (d or "").strip() or (a or "").strip():
                bought_rows.append(dict(id=i, service_type=k, description=d, quantity=q,
                                        supplier=s, amount=a, state="pending"))
    elif record:
        bought_rows = [_row(p) for p in record.purchases]
    else:
        bought_rows = []

    keep = set(record.types if record else [])
    kinds = [s.code for s in active_service_types()]
    kinds += [c for c in keep if c not in kinds]   # an archived one the record already has
    return {
        "bought_rows": bought_rows,
        "supplier_names": [s.name for s in Supplier.query.filter(Supplier.is_active.is_(True)).order_by(Supplier.name).all()],
        "record_types": kinds,
        "ticked_types": ticked,
        "vehicles": _accessible_vehicles(),
        "operators": _accessible_operators(),
        "stock_parts": Part.query.filter(Part.is_active.is_(True))
                                 .order_by(Part.name).all(),
        "part_rows": part_rows,
        **_parts_store_ctx(record),
        "preset_vehicle": request.args.get("vehicle_id", type=int),
        "preset_rule": preset_rule,
        "preset_type": preset_type,
        "today": datetime.utcnow().date().isoformat(),
    }


def _render_record_form(record, error=None):
    tpl = "_record_form.html" if is_modal_request() else "record_form.html"
    status = 422 if (error and is_modal_request()) else 200
    return render_template(tpl, record=record, error=error, **_record_form_ctx(record)), status


@maintenance_bp.route("/maintenance/records")
@login_required
@require_perm("maintenance_record.view")
def records():
    fv = request.args.get("vehicle_id", type=int)
    q = _scoped_records()
    if fv:
        q = q.filter(MaintenanceRecord.vehicle_id == fv)
    search = (request.args.get("q") or "").strip()
    if search:
        # What is remembered about a service: what was done, who did it, and
        # which machine it was on.
        like = "%" + search + "%"
        # The machine is matched through a sub-select rather than a join: the
        # scoped query already joins vehicles, and a second join makes every
        # column of it ambiguous.
        q = q.filter(db.or_(
            MaintenanceRecord.description.ilike(like),
            MaintenanceRecord.supplier.ilike(like),
            MaintenanceRecord.operator_text.ilike(like),
            MaintenanceRecord.driver_id.in_(
                db.session.query(Staff.id).filter(db.or_(
                    Staff.last_name.ilike(like), Staff.first_name.ilike(like)))),
            MaintenanceRecord.vehicle_id.in_(
                db.session.query(Vehicle.id).filter(Vehicle.code.ilike(like))),
            # ...or one of the services done, by its name.
            MaintenanceRecord.id.in_(
                db.session.query(MaintenanceRecordType.record_id)
                .filter(MaintenanceRecordType.type.in_(
                    db.session.query(ServiceType.code).filter(ServiceType.name.ilike(like)))))))
    pagination = (q.order_by(MaintenanceRecord.date.desc(),
                             MaintenanceRecord.id.desc())
                  .paginate(page=request.args.get("page", 1, type=int),
                            per_page=PER_PAGE, error_out=False))
    return render_template("maintenance_records.html", records=pagination.items,
                           pagination=pagination, search=search,
                           vehicles=_accessible_vehicles(), fv=fv)


def _close_alert_for_record(record):
    """When a service is logged, resolve the open alert of the rule it was
    logged against and of every rule scheduling one of the services done."""
    rules = (db.session.query(MaintenanceRule.id)
             .filter(MaintenanceRule.service_type.in_(record.types)))
    cond = Alert.rule_id.in_(rules)
    if record.rule_id:
        cond = db.or_(cond, Alert.rule_id == record.rule_id)
    for al in (Alert.query.filter(Alert.vehicle_id == record.vehicle_id, cond,
                                  Alert.status.in_(("open", "snoozed"))).all()):
        al.status = "resolved"
        al.resolved_at = datetime.utcnow()
        al.resolved_by = current_user.id
        al.resolution_maintenance_id = record.id
        al.resolution_note = "Entretien enregistré"


@maintenance_bp.route("/maintenance/records/new", methods=["GET", "POST"])
@login_required
@require_perm("maintenance_record.create")
def record_new():
    t = get_t()
    if request.method == "POST":
        data, error = _read_record_form(None)
        if error:
            return _render_record_form(None, error)
        vehicle = db.session.get(Vehicle, data["vehicle_id"])
        if needs_approval("maintenance_record.create"):
            submit_change(resource_type="maintenance_record", action="create",
                          fleet_id=vehicle.fleet_id, payload=data)
            flash("success|" + t["maint.record_submitted"])
            return modal_ok() if is_modal_request() else redirect(url_for("maintenance.records"))
        data, money = split_money(data)
        data, lines = split_parts(data)
        data, bought = split_bought(data)
        data, types = split_types(data)
        short = short_parts(None, lines)
        rec = MaintenanceRecord(recorded_by=current_user.id, **data)
        rec.set_types(types)
        db.session.add(rec)
        db.session.flush()
        sync_service_expense(rec, money)
        sync_record_parts(rec, lines)
        sync_bought_parts(rec, bought)
        _close_alert_for_record(rec)
        _maybe_back_in_service(vehicle, rec)
        maintenance_engine.evaluate_vehicle(vehicle)
        log_action("CREATE", "maintenance_record", resource_id=rec.id,
                   fleet_id=vehicle.fleet_id, detail=f"Logged {', '.join(rec.types)} on {vehicle.code}")
        db.session.commit()
        flash("success|" + t["maint.record_created"])
        _flash_short_parts(short)
        return modal_ok() if is_modal_request() else redirect(url_for("maintenance.records"))
    return _render_record_form(None)


@maintenance_bp.route("/maintenance/records/<int:mid>/edit", methods=["GET", "POST"])
@login_required
@require_perm("maintenance_record.edit")
def record_edit(mid):
    record = _get_record_or_404(mid)
    t = get_t()
    if request.method == "POST":
        data, error = _read_record_form(record)
        if error:
            return _render_record_form(record, error)
        vehicle = db.session.get(Vehicle, data["vehicle_id"])
        if needs_approval("maintenance_record.edit", record.recorded_by, record.recorded_at):
            submit_change(resource_type="maintenance_record", action="update",
                          resource_id=record.id, fleet_id=vehicle.fleet_id, payload=data)
            flash("success|" + t["maint.record_submitted"])
            return modal_ok() if is_modal_request() else redirect(url_for("maintenance.records"))
        data, money = split_money(data)
        data, lines = split_parts(data)
        data, bought = split_bought(data)
        data, types = split_types(data)
        short = short_parts(record, lines)
        for k, v in data.items():
            setattr(record, k, v)
        record.set_types(types)
        db.session.flush()
        sync_service_expense(record, money)
        sync_record_parts(record, lines)
        sync_bought_parts(record, bought)
        _maybe_back_in_service(record.vehicle, record)
        maintenance_engine.evaluate_vehicle(vehicle)
        log_action("UPDATE", "maintenance_record", resource_id=record.id,
                   fleet_id=vehicle.fleet_id, detail=f"Edited record #{record.id}")
        db.session.commit()
        flash("success|" + t["maint.record_updated"])
        _flash_short_parts(short)
        return modal_ok() if is_modal_request() else redirect(url_for("maintenance.records"))
    return _render_record_form(record)


@maintenance_bp.route("/maintenance/records/<int:mid>/delete", methods=["POST"])
@login_required
@require_perm("maintenance_record.delete")
def record_delete(mid):
    record = _get_record_or_404(mid)
    t = get_t()
    vid, fleet_id = record.vehicle_id, record.vehicle.fleet_id
    db.session.delete(record)
    db.session.flush()
    maintenance_engine.evaluate_vehicle(db.session.get(Vehicle, vid))
    log_action("DELETE", "maintenance_record", resource_id=mid, fleet_id=fleet_id,
               detail=f"Deleted record #{mid}")
    db.session.commit()
    flash("success|" + t["maint.record_deleted"])
    return redirect(request.referrer or url_for("maintenance.records"))


# ── Alerts ───────────────────────────────────────────────────────────────────


def _scoped_alerts():
    q = Alert.query.join(Vehicle, Alert.vehicle_id == Vehicle.id)
    fids = current_user_fleet_ids()
    if fids is not None:
        q = q.filter(Vehicle.fleet_id.in_(fids))
    return q


def _get_alert_or_404(aid):
    a = db.session.get(Alert, aid)
    if not a:
        abort(404)
    fids = current_user_fleet_ids()
    if fids is not None and a.vehicle.fleet_id not in fids:
        abort(403)
    return a


@maintenance_bp.route("/alerts")
@login_required
@require_perm("alert.view")
def alerts():
    # Lazy re-evaluation (stand-in for the nightly cron).
    maintenance_engine.evaluate_vehicles(_accessible_vehicles())
    db.session.commit()

    show = request.args.get("status") or "active"
    q = _scoped_alerts()
    if show == "active":
        q = q.filter(Alert.status == "open")
    elif show in ("snoozed", "resolved", "dismissed"):
        q = q.filter(Alert.status == show)
    pagination = q.order_by(Alert.triggered_at.desc()).paginate(
        page=request.args.get("page", 1, type=int), per_page=PER_PAGE,
        error_out=False)
    active_count = _scoped_alerts().filter(Alert.status == "open").count()
    snoozed_count = _scoped_alerts().filter(Alert.status == "snoozed").count()
    return render_template("alerts.html", alerts=pagination.items,
                           pagination=pagination, show=show,
                           active_count=active_count, snoozed_count=snoozed_count)


@maintenance_bp.route("/alerts/<int:aid>/snooze", methods=["POST"])
@login_required
@require_perm("alert.resolve")
def alert_snooze(aid):
    a = _get_alert_or_404(aid)
    a.status = "snoozed"
    a.snoozed_until = datetime.utcnow() + timedelta(days=SNOOZE_DAYS)
    log_action("UPDATE", "alert", resource_id=aid, detail="Snoozed alert")
    db.session.commit()
    flash("success|" + get_t()["maint.alert_snoozed"])
    return redirect(url_for("maintenance.alerts"))


# An alert is only "resolved" by logging the actual maintenance (which resets
# the rule counter); there is no manual resolve. Snooze / dismiss handle the
# rest. The engine also auto-resolves an open alert once it's no longer due.


@maintenance_bp.route("/alerts/<int:aid>/dismiss", methods=["POST"])
@login_required
@require_perm("alert.dismiss")
def alert_dismiss(aid):
    a = _get_alert_or_404(aid)
    a.status = "dismissed"
    log_action("UPDATE", "alert", resource_id=aid, detail="Dismissed alert")
    db.session.commit()
    flash("success|" + get_t()["maint.alert_dismissed"])
    return redirect(url_for("maintenance.alerts"))


# ── Service types ────────────────────────────────────────────────────────────
# The kinds of service, kept by whoever keeps the rules, from a dialog over
# the Entretien page the way the store keeps its units: a name is all a
# type is; a type in use is archived, never deleted.


def _service_type_code(name):
    base = slugify(name).replace("-", "_")[:36] or "type"
    code, n = base, 2
    while ServiceType.query.filter_by(code=code).first():
        code = "%s_%d" % (base[:32], n)
        n += 1
    return code


def _render_service_types(error=None):
    rows = ServiceType.query.order_by(ServiceType.sort_order, ServiceType.name).all()
    used = dict(db.session.query(MaintenanceRecordType.type, db.func.count(MaintenanceRecordType.id))
                .group_by(MaintenanceRecordType.type).all())
    for code, n in (db.session.query(MaintenanceRule.service_type, db.func.count(MaintenanceRule.id))
                    .filter(MaintenanceRule.service_type.isnot(None)).group_by(MaintenanceRule.service_type).all()):
        used[code] = used.get(code, 0) + n
    tpl = "_service_types_modal.html" if is_modal_request() else "service_types.html"
    return render_template(tpl, types=rows, used=used, error=error), (422 if error else 200)


def _save_service_type(row):
    t = get_t()
    name = (request.form.get("name") or "").strip()[:60]
    if not name:
        return t.get("list.err.name_required", "Le nom est obligatoire.")
    clash = ServiceType.query.filter(db.func.lower(ServiceType.name) == name.lower())
    if row:
        clash = clash.filter(ServiceType.id != row.id)
    if clash.first():
        return t.get("list.err.name_taken", "Ce nom existe déjà.")
    creating = row is None
    if creating:
        nxt = (db.session.query(db.func.max(ServiceType.sort_order)).scalar() or 0) + 1
        row = ServiceType(code=_service_type_code(name), sort_order=nxt)
        db.session.add(row)
    row.name = name
    log_action("CREATE" if creating else "UPDATE", "service_type", resource_id=row.id,
               detail="%s service type '%s'" % ("Created" if creating else "Renamed", name))
    db.session.commit()
    return None


@maintenance_bp.route("/entretien/types")
@login_required
@require_perm("maintenance_rule.create")
def service_types():
    return _render_service_types()


@maintenance_bp.route("/entretien/types/nouveau", methods=["POST"])
@login_required
@require_perm("maintenance_rule.create")
def service_type_new():
    error = _save_service_type(None)
    if error:
        return _render_service_types(error)
    flash("success|" + get_t().get("list.created", "Ajouté."))
    return modal_ok() if is_modal_request() else redirect(url_for("maintenance.service_types"))


@maintenance_bp.route("/entretien/types/<int:sid>/modifier", methods=["POST"])
@login_required
@require_perm("maintenance_rule.create")
def service_type_edit(sid):
    row = db.session.get(ServiceType, sid)
    if not row:
        abort(404)
    error = _save_service_type(row)
    if error:
        return _render_service_types(error)
    flash("success|" + get_t().get("list.updated", "Modifié."))
    return modal_ok() if is_modal_request() else redirect(url_for("maintenance.service_types"))


@maintenance_bp.route("/entretien/types/<int:sid>/<any(archive,reactivate,delete):what>", methods=["POST"])
@login_required
@require_perm("maintenance_rule.create")
def service_type_action(sid, what):
    """Archive takes a type out of the pickers; the records and rules that
    carry it keep it. Delete is only for one nothing carries."""
    t = get_t()
    row = db.session.get(ServiceType, sid)
    if not row:
        abort(404)
    if what == "delete":
        if (MaintenanceRecordType.query.filter_by(type=row.code).count()
                or MaintenanceRule.query.filter_by(service_type=row.code).count()):
            blocked = t.get("list.err.delete_blocked", "Impossible de supprimer : cet élément est utilisé.")
            if is_modal_request():
                return _render_service_types(blocked)
            flash("error|" + blocked)
            return redirect(url_for("maintenance.service_types"))
        log_action("DELETE", "service_type", resource_id=sid, detail="Deleted service type '%s'" % row.name)
        db.session.delete(row)
        msg = "list.deleted"
    else:
        row.is_active = what == "reactivate"
        log_action("UPDATE", "service_type", resource_id=sid, detail="%s service type '%s'" % (what.title(), row.name))
        msg = "list.archived" if what == "archive" else "list.reactivated"
    db.session.commit()
    flash("success|" + t.get(msg, "Fait."))
    return modal_ok() if is_modal_request() else redirect(url_for("maintenance.service_types"))
