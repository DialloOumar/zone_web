"""Zone Web — Flask application entry point.

Skeleton: auth (Flask-Login), permission helpers (has_perm), scope helper
(scoped) that filters by current user's category access, base routes, and
the bootstrap CLI commands (seed-permissions, seed-system-roles,
seed-default-categories, seed-super-admin).

Domain routes (vehicles, daily entries, maintenance, expenses, alerts,
admin pages) come in subsequent sprints.
"""
import logging
from decimal import Decimal, InvalidOperation
import os
import re
from datetime import date, datetime, timedelta
from functools import wraps

import click
from dotenv import load_dotenv
from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from flask_login import (LoginManager, current_user, login_required,
                         login_user, logout_user)
from flask_migrate import Migrate

import s3_storage
from languages import TRANSLATIONS
from models import (Alert, AppSetting, AuditLog, Citerne, DailyEntry, Expense, ExpenseShare,
                    Fleet, FleetRate, FuelMovement, MaintenanceRecord,
                    MaintenanceRule, Operator, PendingChange, Permission, Role,
                    RolePermission, Staff, User, UserFleet, Vehicle, VehicleCategory, db)

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s :: %(message)s")
log = logging.getLogger("zone_web")


# ── App factory (single instance for simplicity, like batmex) ────────────────

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-fallback-change-me")
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
    "DATABASE_URL", "sqlite:///zone.db"
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 16 MB upload cap (Pillow-resized afterwards)

db.init_app(app)
migrate = Migrate(app, db)

login_manager = LoginManager(app)
login_manager.login_view = "login"
# Flask-Login queues "Please log in to access this page." when it bounces an
# anonymous visitor. The flash survives the redirect *and* the login itself, so
# it lands on the first page after signing in — telling someone who just
# authenticated to authenticate, in English, on a French-first app. The login
# screen already says why you are there.
login_manager.login_message = None


@login_manager.user_loader
def _load_user(user_id):
    # An archived login is out at its next click, even with a session open.
    user = db.session.get(User, int(user_id))
    return user if user is not None and user.is_active else None


# ── i18n helper ──────────────────────────────────────────────────────────────


APP_VERSION = "0.2.1"  # release number, shown to humans


def _static_version():
    """Cache-busting stamp for /static URLs: the newest mtime under static/.

    Derived, not hand-maintained. A manually bumped constant is only as good as
    the memory of whoever edits a stylesheet — forget it once and every browser
    keeps serving the old CSS/JS with no sign anything is wrong. Computed once
    at import (a few ms), so it changes whenever the app restarts on a deploy
    with modified assets.
    """
    newest = 0
    for root, _dirs, files in os.walk(app.static_folder):
        for name in files:
            try:
                newest = max(newest, os.stat(os.path.join(root, name)).st_mtime)
            except OSError:      # file vanished mid-walk; it just misses the stamp
                pass
    return str(int(newest)) if newest else APP_VERSION


STATIC_VERSION = _static_version()


def current_lang():
    """Pick the language for this request: logged-in user preference, then
    session, then APP_DEFAULT_LANG env, default 'fr'.
    """
    if current_user.is_authenticated and getattr(current_user, "lang", None):
        return current_user.lang
    if session.get("lang"):
        return session["lang"]
    try:
        configured = _get_setting("default_lang", None)
    except Exception:
        configured = None  # DB not migrated yet — fall back to env
    return configured or os.environ.get("APP_DEFAULT_LANG", "fr")


def get_t():
    """Return the translation dict for the current request."""
    lang = current_lang()
    return TRANSLATIONS.get(lang, TRANSLATIONS["fr"])


@app.route("/set-language/<lang>")
def set_language(lang):
    if lang in TRANSLATIONS:
        session["lang"] = lang
        if current_user.is_authenticated:
            current_user.lang = lang
            db.session.commit()
    return redirect(request.referrer or url_for("dashboard"))


THEMES = ("light", "dark")


@app.route("/set-theme/<theme>")
def set_theme(theme):
    """Remember light or dark for a year.

    A cookie rather than the session: the choice has to survive closing the
    browser, and it has to apply to the login page, before anyone is known.
    """
    if theme not in THEMES:
        abort(404)
    resp = redirect(request.referrer or url_for("dashboard"))
    resp.set_cookie("theme", theme, max_age=60 * 60 * 24 * 365, samesite="Lax")
    return resp


def _category_label(code):
    """Deferred import: blueprints are loaded at the bottom of this file."""
    from blueprints.expenses import category_label
    return category_label(code)


def _notif_bell():
    from blueprints.notifications import bell
    return bell()


def _notif_text(kind, params):
    from blueprints.notifications import text
    return text(kind, params)


@app.context_processor
def _inject_globals():
    """Make `t`, `has_perm`, `lang`, `v` callable inside Jinja templates."""
    can_approve_any = current_user.is_authenticated and (
        current_user.is_super_admin or
        any(uf.role and uf.role.can_approve for uf in current_user.user_fleets)
    )
    pending_approvals = 0
    if can_approve_any:
        q = PendingChange.query.filter_by(status="pending")
        if not current_user.is_super_admin:
            fids = [uf.fleet_id for uf in current_user.user_fleets
                    if uf.role and uf.role.can_approve]
            q = q.filter(PendingChange.fleet_id.in_(fids))
        pending_approvals = q.count()
    # The current user's own in-flight requests, for the "Mes demandes" badge.
    my_pending = 0
    if current_user.is_authenticated and not current_user.is_super_admin:
        my_pending = PendingChange.query.filter_by(
            requested_by=current_user.id, status="pending").count()
    # Active maintenance alerts (open only; snoozed are deferred), scoped — for
    # the "Alertes" badge.
    active_alerts = 0
    if current_user.is_authenticated and has_perm("alert.view"):
        aq = Alert.query.filter(Alert.status == "open")
        fids = current_user_fleet_ids()
        if fids is not None:
            aq = (aq.join(Vehicle, Alert.vehicle_id == Vehicle.id)
                    .filter(Vehicle.fleet_id.in_(fids)))
        active_alerts = aq.count()
    return {
        "t": get_t(),
        "lang": current_lang(),
        "v": STATIC_VERSION,
        "has_perm": has_perm,
        # The bell in the top bar, worked out only where the page asks for it.
        "notif_bell": _notif_bell,
        "notif_text": _notif_text,
        # Fresh 1-hour presigned URL for a private S3 object (photo). Returns
        # None when the key is empty or storage isn't configured.
        "photo_url": s3_storage.signed_url,
        # A vehicle's picture wherever one is shown: its photo, or else its
        # category's drawing with its number written in, or None for neither.
        "vehicle_image": _vehicle_image,
        # The name of a stored expense category, for the rows that still carry one.
        "category_label": _category_label,
        # The name of a unit the store counts in, from its code.
        "unit_label": _unit_label,
        # The name of a kind of service, from its code.
        "service_type_label": _service_type_label,
        # Whole days from an ISO date to today, for "en panne depuis 12 jours".
        "days_since": lambda iso: max(0, (date.today() - date.fromisoformat(iso)).days) if iso else 0,
        # Whether a person has a stamp or signature to print.
        "user_has_stamp": user_has_stamp,
        "is_super_admin": current_user.is_authenticated and current_user.is_super_admin,
        # Shows the accounting pages of the Finance section in the drawer.
        "finance_visible": can_enter_finance(),
        # Orders waiting for a signature this person can give, for the
        # drawer's badge on Bons de commande.
        "orders_to_sign": _orders_to_sign(),
        "sees_orders": _sees_orders(),
        "cashier_only": cashier_only(),
        # Whoever holds the "approves_payroll" box reaches the month's pay to
        # validate it, even without the payroll permissions.
        "user_approves_payroll": _user_approves_payroll,
        "can_approve_any": can_approve_any,
        "pending_approvals": pending_approvals,
        "my_pending": my_pending,
        "active_alerts": active_alerts,
        "currency": _get_setting("currency", "GNF"),
        # Every query argument except the page number, so a pager can link to
        # the next page without dropping the filters that made the list.
        "page_args": _page_args,
        # "light", "dark", or empty when nobody has chosen and the machine's own
        # setting decides.
        "theme": request.cookies.get("theme") if request.cookies.get("theme") in THEMES else "",
    }


def _vehicle_image(v):
    """{"url", "drawing"} for the picture to show for a vehicle, or None.

    Its own photo comes first. Without one — or when storage cannot sign the
    photo's URL — its category's drawing is used, if the category has one.
    `drawing` tells the page to show the whole picture rather than crop it to
    a square, which on a wide drawing would leave a slice of bodywork.
    """
    if v is None:
        return None
    if v.photo_key:
        url = s3_storage.signed_url(v.photo_key)
        if url:
            return {"url": url, "drawing": False}
    from vehicle_images import drawing_tag, is_default_image
    cat = v.category
    if cat is not None and is_default_image(cat.default_image):
        # The tag in the address changes with the type, its drawing and the
        # number; without it the browser kept showing the old type's picture.
        return {"url": url_for("vehicles.image", vid=v.id,
                               v=drawing_tag(cat.default_image, v.code)),
                "drawing": True}
    return None


def _user_approves_payroll():
    """Whether the current user holds the "validates the pay" box on one of
    their roles. The super admin validates anything."""
    if not current_user.is_authenticated:
        return False
    if current_user.is_super_admin:
        return True
    return any(uf.role and uf.role.approves_payroll for uf in current_user.user_fleets)


def payroll_approver_exists():
    """Whether any active role holds the box. While none does, whoever
    prepares the pay closes the month alone."""
    from models import Role
    return Role.query.filter_by(approves_payroll=True, is_active=True).first() is not None


def cashier_only():
    """True for someone who keeps the box and nothing of the company's own
    money: no bills, no invoicing, no accounting. They see the purses that
    are owed back -- the boss's money, an agent's advance -- and not the
    company's accounts, which are the Factures and Comptes pages' business."""
    if not current_user.is_authenticated or current_user.is_super_admin:
        return False
    return (has_perm("expense.view") and not any(has_perm(p) for p in (
        "supplier_invoice.view", "supplier_invoice.create", "invoicing.view", "invoicing.manage",
        "accounting.view", "accounting.manage")))


def _sees_orders():
    """Whether the purchase orders are open to the current user: the
    permission, or a signature to give on them."""
    if not current_user.is_authenticated:
        return False
    try:
        from blueprints.purchases import may_read_orders
        return may_read_orders()
    except Exception:
        return False


def _orders_to_sign():
    """How many purchase orders wait for a signature the current user can
    give; zero for anyone who signs nothing. Cheap, read once per request."""
    if not current_user.is_authenticated:
        return 0
    try:
        from blueprints.purchases import PENDING_BY_ROLE, user_approves
        from models import PurchaseOrder
        waiting = [st for role, st in PENDING_BY_ROLE.items() if user_approves(role)]
        if not waiting:
            return 0
        return PurchaseOrder.query.filter(PurchaseOrder.status.in_(waiting)).count()
    except Exception:
        return 0


def _service_type_label(code):
    """"Vidange" for "oil_change": the team's own name for a kind of
    service, read once per request; a code the table no longer has falls
    back to the old built-in label, then to the code."""
    if not code:
        return ""
    names = getattr(g, "_service_type_names", None)
    if names is None:
        from models import ServiceType
        names = {s.code: s.name for s in ServiceType.query.all()}
        g._service_type_names = names
    return names.get(code) or get_t().get("maint.rtype." + code, code)


def _unit_label(code):
    """"pièce" for "piece": the store's own name for a unit, read once per
    request. A code the table no longer has falls back to the old built-in
    label, then to the code itself."""
    if not code:
        return ""
    names = getattr(g, "_unit_names", None)
    if names is None:
        from models import PartUnit
        names = {u.code: u.name for u in PartUnit.query.all()}
        g._unit_names = names
    return names.get(code) or get_t().get("unit." + code, code)


def _page_args():
    args = request.args.to_dict(flat=False)
    args.pop("page", None)
    return args


# ── Money, read and written ──────────────────────────────────────────────────
#
# Amounts here run to seven and eight digits, and a wall of them is unreadable:
# 5000000 and 50000000 look alike long enough to key one for the other. So every
# figure on screen is grouped in threes, and so is every figure being typed --
# main.js groups a money field as it is filled in.
#
# The separator is a no-break space, not a comma. French reads a comma as the
# decimal mark, so "1,500,000" says something else entirely to the people using
# this, and the space is what they write by hand anyway. No-break so a figure
# never breaks across two lines.
THIN_SPACE = "\u00a0"


@app.template_filter("dmy")
def _dmy(value):
    """A stored YYYY-MM-DD read the way it is read here: 10/02/2027."""
    s = str(value or "")
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return "%s/%s/%s" % (s[8:], s[5:7], s[:4])
    return s


@app.template_filter("num")
def _num(value):
    """An integer grouped for reading: 1 500 000. Anything that is not a number
    is handed back untouched, so a filter can never blank a field.

    A Decimal -- the client's bills, which carry cents -- keeps its cents when
    it has any: 2 306 273 785,20. A whole one prints exactly as before."""
    if isinstance(value, Decimal):
        cents = value.quantize(Decimal("0.01"))
        if cents != cents.to_integral_value():
            whole, frac = "{:.2f}".format(abs(cents)).split(".")
            sign = "-" if cents < 0 else ""
            return sign + "{:,}".format(int(whole)).replace(",", THIN_SPACE) + "," + frac
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return value
    return "{:,}".format(n).replace(",", THIN_SPACE)


@app.template_filter("money_field")
def _money_field(value):
    """A money amount as a form field holds it: digits, and a comma before
    the cents only when there are cents ("1500000", "2306273785,20"). The
    page groups it as it is shown."""
    if value is None or value == "":
        return ""
    try:
        d = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return value
    if d == d.to_integral_value():
        return str(int(d))
    return "{:.2f}".format(d).replace(".", ",")


@app.template_filter("qty")
def _qty(value):
    """A quantity, which unlike money may not be whole: 1 250, or 2.5 litres.

    Grouped the same way, and for the same reason — and the fraction keeps its
    point, because a comma there would be read as the thousands separator by
    exactly the readers a comma every three digits already misleads.
    """
    try:
        f = float(value)
    except (TypeError, ValueError):
        return value
    text = "{:.10g}".format(f)
    if "e" in text or "E" in text:      # too big or too small to group sensibly
        return text
    sign, text = ("-", text[1:]) if text.startswith("-") else ("", text)
    whole, _, frac = text.partition(".")
    whole = "{:,}".format(int(whole or 0)).replace(",", THIN_SPACE)
    return sign + whole + ("." + frac if frac else "")


# Everything the grouping puts in, plus what someone might type themselves: the
# spaces, the no-break spaces the page inserts, an apostrophe, a comma out of
# habit. In a currency without decimals they all mean the same thing -- nothing.
_AMOUNT_JUNK = str.maketrans("", "", " \u00a0\u202f\u2009,'")


def parse_money(raw):
    """A money field that may carry cents, back to a Decimal with two places.

    "2 306 273 785,20" and "2306273785.20" both read as 2306273785.20. A
    comma or a point counts as the decimal mark only when it is the last one
    and one or two digits follow it; any other is a grouping mark, as typed
    in "1.500.000". Returns None when it is not a number at all."""
    s = (raw or "").strip()
    for ch in (" ", " ", " ", " ", "'"):
        s = s.replace(ch, "")
    if not s:
        return None
    m = re.search(r"[.,](\d{1,2})$", s)
    if m:
        whole, frac = s[:m.start()], m.group(1)
    else:
        whole, frac = s, ""
    whole = whole.replace(",", "").replace(".", "")
    if not whole:
        whole = "0"
    if not whole.lstrip("-").isdigit():
        return None
    try:
        return Decimal(whole + ("." + frac if frac else "")).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def parse_amount(raw):
    """A money field as it was typed, back to a whole number.

    Returns None when it is not a number at all, which every caller reports as
    "give a valid amount" -- one reading of a money field for the whole app, so
    a separator the page itself inserted can never be rejected on save.
    """
    try:
        return int(round(float((raw or "").strip().translate(_AMOUNT_JUNK))))
    except (TypeError, ValueError):
        return None


# ── Access control: categories, permissions, scoping ─────────────────────────


def current_user_categories():
    """Return the list of VehicleCategory codes the current user is allowed to
    act on, or None for super admin (no restriction).
    """
    if not current_user.is_authenticated:
        return []
    if current_user.is_super_admin:
        return None
    cats = set()
    for uf in current_user.user_fleets:
        if uf.fleet and uf.fleet.categories:
            cats.update(uf.fleet.categories)
    return sorted(cats)


def current_user_fleet_ids():
    if not current_user.is_authenticated:
        return []
    if current_user.is_super_admin:
        return None
    return [uf.fleet_id for uf in current_user.user_fleets]


def with_current_fleet(fleets, current_fleet):
    """Add a record's own fleet to a form's active-fleet list when that fleet
    is archived — so editing a record that lives on a mothballed fleet keeps
    its fleet selectable (you can't newly assign to an archived fleet, but you
    won't silently move an existing record off it either)."""
    if current_fleet and not current_fleet.is_active and current_fleet not in fleets:
        return fleets + [current_fleet]
    return fleets


# Modules kept in the code but hidden from everyone for now — the seed for the
# future paid tier. A permission listed here reads as "not held" for every user
# (super admin included), which hides its nav entry, onboarding step and help
# section, and 403s its routes. Roles and seed data are left untouched, so
# dropping a key from this set brings the module straight back.
HIDDEN_PERMS = set()


def has_perm(perm_key):
    """True if the current user holds the given permission via any of their
    fleet assignments. Super admin always passes. Cached per request.
    """
    if not current_user.is_authenticated:
        return False
    if perm_key in HIDDEN_PERMS:
        return False
    if current_user.is_super_admin:
        return True
    cache = getattr(g, "_user_perms", None)
    if cache is None:
        perms = set()
        for uf in current_user.user_fleets:
            if uf.role:
                for rp in uf.role.role_permissions:
                    # A permission pruned from the catalog leaves its row
                    # on the role; that must not take the whole page down.
                    if rp.permission is not None:
                        perms.add(rp.permission.key)
        g._user_perms = perms
        cache = perms
    return perm_key in cache


def can_enter_finance():
    """Who may open the accounting pages of the Finance section, the plan
    and the journal: whoever holds an accounting permission (the super
    admin holds them all)."""
    return current_user.is_authenticated and (has_perm("accounting.view") or has_perm("accounting.manage"))


def can_approve_in_fleet(fleet_id):
    """True if the user's role in this fleet has can_approve=True."""
    if not current_user.is_authenticated:
        return False
    if current_user.is_super_admin:
        return True
    uf = next((uf for uf in current_user.user_fleets if uf.fleet_id == fleet_id), None)
    return bool(uf and uf.role and uf.role.can_approve)


def needs_approval(action_key, record_created_by=None, record_created_at=None):
    """Decide whether an action requires approval.

    Three short-circuits return False (action applies immediately):
      1. Super admin always direct.
      2. Fleet manager (can_approve) acting in their own fleet always direct.
      3. Original creator within the grace window always direct.

    Otherwise, look up the RolePermission for this action — if requires_approval
    is True, the action queues into PendingChange.
    """
    if not current_user.is_authenticated:
        return False
    if current_user.is_super_admin:
        return False
    if record_created_by == current_user.id and record_created_at:
        grace_minutes = int(_get_setting("grace_period_minutes", "15"))
        if datetime.utcnow() - record_created_at < timedelta(minutes=grace_minutes):
            return False
    # Look up the requires_approval flag on the user's effective role for this
    # permission. Across multiple fleets we conservatively pick "requires
    # approval" if ANY assignment marks it so — the user can submit via the
    # stricter fleet's queue.
    for uf in current_user.user_fleets:
        if uf.role:
            for rp in uf.role.role_permissions:
                if rp.permission.key == action_key:
                    return bool(rp.requires_approval)
    return False  # no permission at all — caller should have already 403'd


def require_perm(perm_key):
    """Decorator: 403 if the user doesn't have the permission."""
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if not has_perm(perm_key):
                abort(403)
            return f(*args, **kwargs)
        return wrapped
    return decorator


def require_any_perm(*perm_keys):
    """Decorator: 403 unless the user holds at least one of the permissions.
    For a screen two kinds of people share -- the cashier and whoever records
    supplier bills both keep the list of accounts."""
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if not any(has_perm(k) for k in perm_keys):
                abort(403)
            return f(*args, **kwargs)
        return wrapped
    return decorator


def super_admin_required(f):
    """Decorator: 403 unless the user is the super admin. Used on all
    configuration routes.
    """
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not (current_user.is_authenticated and current_user.is_super_admin):
            abort(403)
        return f(*args, **kwargs)
    return wrapped


def scoped(model, *, category_attr="category_id", fleet_attr="fleet_id"):
    """Return a base query filtered to what the current user is allowed to see.

    For models with a fleet_id column: filter by user's assigned fleets.
    For models like DailyEntry that go through Vehicle: caller passes their
    own join (this helper covers the simple direct-FK case only).
    """
    q = model.query
    # Soft-deleted rows are gone from every UI (kept only for history/FKs).
    if hasattr(model, "deleted_at"):
        q = q.filter(model.deleted_at.is_(None))
    if current_user.is_super_admin:
        return q
    fleet_ids = current_user_fleet_ids() or []
    if hasattr(model, fleet_attr):
        q = q.filter(getattr(model, fleet_attr).in_(fleet_ids))
    return q


# ── Audit helper ─────────────────────────────────────────────────────────────


def log_action(action, resource_type, *, resource_id=None, detail=None, fleet_id=None):
    """Record an audit log row. Best-effort — never raises."""
    try:
        if not current_user.is_authenticated:
            return
        # Snapshot the user's name + role at time of action — survives renames.
        # Someone on several fleets, or with long role names, joins to more
        # than the column holds: cut, never fail -- a login once died on it.
        role_snapshot = "super_admin" if current_user.is_super_admin else (
            ", ".join(sorted({uf.role.name for uf in current_user.user_fleets if uf.role})) or "—"
        )
        if len(role_snapshot) > 80:
            role_snapshot = role_snapshot[:77] + "..."
        entry = AuditLog(
            user_id=current_user.id,
            username=current_user.username[:120],
            actor_role=role_snapshot,
            fleet_id=fleet_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=(detail or "")[:255],
            ip_address=request.remote_addr,
        )
        db.session.add(entry)
    except Exception as e:
        log.warning("audit log failed: %s", e)


def _get_setting(key, default=None):
    s = db.session.get(AppSetting, key)
    return s.value if s else default


def slugify(text):
    """Lowercase, hyphenate, strip non-word chars — for fleet / role slugs."""
    s = re.sub(r"[^\w\s-]", "", (text or "").strip().lower())
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return s or "item"


def submit_change(*, resource_type, action, fleet_id, payload, resource_id=None, reason=None):
    """Park a change in the approval queue as a PendingChange row.

    Feature modules call this when needs_approval() is True: instead of
    applying the change, the proposed state is stored for a reviewer with
    can_approve on the fleet. The Approvals UI (built later) replays the
    payload on approval. Returns the created row.
    """
    pc = PendingChange(
        requested_by=current_user.id,
        resource_type=resource_type,
        resource_id=resource_id,
        action=action,
        payload=payload,
        reason=reason,
        fleet_id=fleet_id,
        status="pending",
    )
    db.session.add(pc)
    log_action("SUBMIT", resource_type, resource_id=resource_id, fleet_id=fleet_id,
               detail=f"Submitted {action} for approval")
    db.session.commit()
    return pc


def pending_change_exists(resource_type, resource_id):
    """True if an unresolved change is already queued for this exact record.

    Used to block duplicate or conflicting edit/delete submissions: a record
    stays locked until its pending change is approved or rejected.
    """
    if not resource_id:
        return False
    return db.session.query(PendingChange.id).filter_by(
        resource_type=resource_type, resource_id=resource_id,
        status="pending").first() is not None


def is_modal_request():
    """True when a request originates from the modal layer (fetch + header).

    Lets form routes serve a bare partial / JSON to the dialog while still
    rendering full pages for direct navigation and no-JS clients.
    """
    return request.headers.get("X-Requested-With") == "fetch"


def modal_ok():
    """Success response for a modal form submit — the client reloads to pick
    up the flash message and the refreshed list."""
    return jsonify(ok=True)


# ── Base routes (auth + landing placeholder) ─────────────────────────────────


# Localized short month labels for the spend-trend chart (index = month - 1).
MONTH_ABBR = {
    "fr": ["janv.", "févr.", "mars", "avr.", "mai", "juin",
           "juil.", "août", "sept.", "oct.", "nov.", "déc."],
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
}


MONTH_NAMES = {
    "fr": ["janvier", "février", "mars", "avril", "mai", "juin",
           "juillet", "août", "septembre", "octobre", "novembre", "décembre"],
    "en": ["January", "February", "March", "April", "May", "June",
           "July", "August", "September", "October", "November", "December"],
}


def _dashboard_period(now):
    """The period the dashboard's figures cover, from ?period=: a year
    ("2026") or a month ("2026-09"). A year by default; never past the
    current one. Returns (period, kind, like, label_parts) where kind is
    "year" or "month" and like matches the dates in it."""
    raw = (request.args.get("period") or "").strip()
    cur_year, cur_month = now.strftime("%Y"), now.strftime("%Y-%m")
    if re.fullmatch(r"\d{4}-\d{2}", raw) and "01" <= raw[5:] <= "12":
        period = min(raw, cur_month)
        return period, "month", period + "%", (int(period[:4]), int(period[5:]))
    if re.fullmatch(r"\d{4}", raw):
        period = min(raw, cur_year)
        return period, "year", period + "%", (int(period), None)
    return cur_year, "year", cur_year + "%", (int(cur_year), None)


def _months_of(period, kind, now):
    """The months a chart runs over: the twelve of a year (up to the current
    month when it is this year), or the six ending at a month."""
    if kind == "year":
        last = 12 if period < now.strftime("%Y") else now.month
        return ["%s-%02d" % (period, m) for m in range(1, last + 1)]
    y, m = int(period[:4]), int(period[5:])
    return _months_back(datetime(y, m, 1), 6)


def _months_back(now, n=6):
    """The last n months as 'YYYY-MM', oldest first."""
    out = []
    y, m = now.year, now.month
    for i in range(n - 1, -1, -1):
        yy, mm = y, m - i
        while mm <= 0:
            mm += 12
            yy -= 1
        out.append("%04d-%02d" % (yy, mm))
    return out


def _dashboard_charts(fleet_ids, now, lang, period=None, kind="year"):
    """Build the operational dashboard series, fleet-scoped, over a period:
    a year or a month.

    1. activity_trend — worked hours & trips per month: the year's months,
       or the six ending at the month.
    2. daily_entries  — entries logged per day of the month, which is where
       gaps in the daily logging discipline show up; per month of the year.
    3. top_vehicles   — the busiest machines over the period, each in its own unit.
    4. fuel_trend     — litres filled per month, same months as 1.
    """
    abbr = MONTH_ABBR.get(lang, MONTH_ABBR["en"])
    co = db.func.coalesce
    if period is None:
        period, kind = now.strftime("%Y"), "year"

    def scope(q, model=Vehicle):
        return q.filter(model.fleet_id.in_(fleet_ids)) if fleet_ids is not None else q

    months = _months_of(period, kind, now)
    month_labels = [abbr[int(mo[5:]) - 1] for mo in months]

    # 1. Hours & trips per month.
    ym = db.func.substr(DailyEntry.date, 1, 7)
    q = (db.session.query(ym, co(db.func.sum(DailyEntry.hours), 0.0),
                          co(db.func.sum(DailyEntry.trips), 0))
         .join(Vehicle, DailyEntry.vehicle_id == Vehicle.id)
         .filter(ym.in_(months)))
    per_month = {mo: (float(h or 0), int(tr or 0)) for mo, h, tr in scope(q).group_by(ym).all()}

    # 2. Entries per day of the month, or per month of the year.
    if kind == "month":
        y, m = int(period[:4]), int(period[5:])
        first = date(y, m, 1)
        last = date(y + (m == 12), (m % 12) + 1, 1) - timedelta(days=1)
        if period == now.strftime("%Y-%m"):
            last = min(last, now.date())
        days = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
        q = (db.session.query(DailyEntry.date, db.func.count(DailyEntry.id))
             .join(Vehicle, DailyEntry.vehicle_id == Vehicle.id)
             .filter(DailyEntry.date.in_(days)))
        per_day = dict(scope(q).group_by(DailyEntry.date).all())
        entries_labels = [d[8:] for d in days]
        entries_values = [int(per_day.get(d, 0)) for d in days]
    else:
        q = (db.session.query(ym, db.func.count(DailyEntry.id))
             .join(Vehicle, DailyEntry.vehicle_id == Vehicle.id)
             .filter(ym.in_(months)))
        per_mo = dict(scope(q).group_by(ym).all())
        entries_labels = month_labels
        entries_values = [int(per_mo.get(mo, 0)) for mo in months]

    # 3. Busiest machines over the period — ranked on each one's own unit, and
    #    kept in two series so hours and trips are never drawn as the same thing.
    like = period + "%"
    q = (db.session.query(Vehicle.code, VehicleCategory.unit_type,
                          co(db.func.sum(DailyEntry.hours), 0.0),
                          co(db.func.sum(DailyEntry.trips), 0))
         .join(Vehicle, DailyEntry.vehicle_id == Vehicle.id)
         .join(VehicleCategory, Vehicle.category_id == VehicleCategory.id)
         .filter(DailyEntry.date.like(like)))
    ranked = []
    for code, unit, hrs, trp in scope(q).group_by(Vehicle.id, Vehicle.code,
                                                  VehicleCategory.unit_type).all():
        value = float(hrs or 0) if unit == "hours" else float(trp or 0)
        if value > 0:
            ranked.append((code, unit, value))
    ranked.sort(key=lambda r: r[2], reverse=True)
    ranked = ranked[:10]

    # 4. Litres that went into machines per month. Drawn from the movements —
    #    a distribution out of a citerne, or a fill taken straight at the pump.
    #    Rentrées are left out: filling a tank is not burning fuel, and counting
    #    both would show every litre twice.
    ymf = db.func.substr(FuelMovement.date, 1, 7)
    q = (db.session.query(ymf, co(db.func.sum(FuelMovement.liters), 0.0))
         .join(Vehicle, FuelMovement.vehicle_id == Vehicle.id)
         .filter(FuelMovement.kind.in_(("distribution", "direct")), ymf.in_(months)))
    per_month_fuel = dict(scope(q).group_by(ymf).all())

    return {
        "activity_trend": {
            "labels": month_labels,
            "hours": [round(per_month.get(mo, (0, 0))[0], 1) for mo in months],
            "trips": [per_month.get(mo, (0, 0))[1] for mo in months],
        },
        "daily_entries": {
            "labels": entries_labels,
            "values": entries_values,
        },
        "top_vehicles": {
            "labels": [code for code, _, _ in ranked],
            "hours": [round(val, 1) if unit == "hours" else 0 for _, unit, val in ranked],
            "trips": [int(val) if unit == "trips" else 0 for _, unit, val in ranked],
        },
        "fuel_trend": {
            "labels": month_labels,
            "values": [round(float(per_month_fuel.get(mo, 0) or 0), 1) for mo in months],
        },
    }


def _home_url():
    """Best landing URL for the current user: their dashboard if they may see
    it, otherwise the first page their role can open. Never strands a user on
    a 403 after login."""
    candidates = [
        ("dashboard.view", "dashboard"),
        ("vehicle.view", "vehicles.index"),
        ("entry.view", "entries.roster_index"),
        ("operator.view", "operators.index"),
        ("staff.view", "staff.index"),
        ("carburant.view", "carburant.index"),
        ("expense.view", "expenses.index"),
        ("supplier_invoice.view", "supplier_invoices.index"),
        ("insights.view", "insights.index"),
        ("invoicing.view", "invoicing.index"),
        ("alert.view", "maintenance.alerts"),
        ("maintenance_record.view", "maintenance.records"),
        ("report.view", "entries.index"),
    ]
    for perm, endpoint in candidates:
        if has_perm(perm):
            return url_for(endpoint)
    return url_for("change_password")  # always available to a logged-in user


def _onboarding_steps():
    """The first-run guide for the current user, in setup→ops→piloting order,
    filtered to what their role can actually do. Each step's `done` ticks the
    box when the data already exists (None = a how-to, not a one-time setup)."""
    t = get_t()
    steps = []

    def add(icon, key, endpoint, done=None, **kw):
        steps.append({
            "icon": icon, "done": done,
            "title": t.get("tour.%s.t" % key, key),
            "desc": t.get("tour.%s.d" % key, ""),
            "url": url_for(endpoint, **kw) if endpoint else None,
        })

    # Phase 1 — configuration (super admin only)
    if current_user.is_super_admin:
        add("workspaces", "fleets", "admin.fleets",
            done=Fleet.query.filter_by(is_active=True).count() > 0)
        add("badge", "operators", "operators.index",
            done=Operator.query.filter_by(is_active=True).count() > 0)
        add("directions_bus", "vehicles", "vehicles.index",
            done=Vehicle.query.filter_by(is_active=True).count() > 0)
        add("group", "users", "admin.users",
            done=User.query.filter_by(is_super_admin=False).count() > 0)
        add("rule", "rules", "maintenance.rules",
            done=MaintenanceRule.query.count() > 0)

    # Phase 2 — daily operations
    if has_perm("entry.create"):
        add("fact_check", "entry", "entries.roster_index")
    if has_perm("carburant.create"):
        add("local_gas_station", "carburant", "carburant.index")
    if has_perm("expense.create"):
        add("payments", "expense", "expenses.index")
    if has_perm("supplier_invoice.create"):
        add("receipt_long", "supplier_invoice", "supplier_invoices.index")
    if has_perm("maintenance_record.create"):
        add("handyman", "maint", "maintenance.records")
    if has_perm("alert.view"):
        add("warning", "alerts", "maintenance.alerts")

    # Phase 3 — piloting
    if has_perm("dashboard.view"):
        add("space_dashboard", "dashboard", "dashboard")
    if has_perm("insights.view"):
        add("query_stats", "insights", "insights.index")
    if has_perm("invoicing.view"):
        add("request_quote", "invoicing", "invoicing.index")
    return steps


@app.route("/bienvenue")
@login_required
def welcome():
    """Role-based first-login guide (also reachable later via 'Revoir le guide')."""
    return render_template("welcome.html", steps=_onboarding_steps(),
                           first_time=current_user.tour_seen_at is None)


@app.route("/bienvenue/termine", methods=["POST"])
@login_required
def welcome_done():
    if current_user.tour_seen_at is None:
        current_user.tour_seen_at = datetime.utcnow()
        db.session.commit()
    return redirect(_home_url())


@app.route("/aide")
@login_required
def help_page():
    """In-app help, filtered to the topics the current user's access unlocks."""
    from help_content import HELP_SECTIONS

    def _visible(section):
        gate = section["gate"]
        if gate.get("always"):
            return True
        if gate.get("super_admin"):
            return current_user.is_super_admin
        return any(has_perm(p) for p in gate.get("perms", []))

    sections = [s for s in HELP_SECTIONS if _visible(s)]
    # A section is illustrated when static/images/help/<id>.png exists.
    img_dir = os.path.join(app.static_folder, "images", "help")
    have_img = {f[:-4] for f in os.listdir(img_dir)
                if f.endswith(".png")} if os.path.isdir(img_dir) else set()
    return render_template("help.html", sections=sections, have_img=have_img)


@app.route("/")
@login_required
def dashboard():
    """Landing page with at-a-glance KPI cards, scoped to the user's fleets."""
    if not has_perm("dashboard.view"):
        return redirect(_home_url())
    fleet_ids = current_user_fleet_ids()  # None for super admin = no restriction
    vq = Vehicle.query
    oq = Operator.query
    aq = Alert.query.filter(Alert.status == "open")
    if fleet_ids is not None:
        vq = vq.filter(Vehicle.fleet_id.in_(fleet_ids))
        oq = oq.filter(Operator.fleet_id.in_(fleet_ids))
        aq = aq.join(Vehicle, Alert.vehicle_id == Vehicle.id).filter(Vehicle.fleet_id.in_(fleet_ids))
    # The period's operational activity, straight from the daily entries: a
    # year by default, or a month, chosen at the top of the page.
    now = datetime.utcnow()
    period, kind, like, (p_year, p_month) = _dashboard_period(now)
    lang = current_lang()
    period_label = ("%s %d" % (MONTH_NAMES.get(lang, MONTH_NAMES["en"])[p_month - 1].capitalize(), p_year)
                    if kind == "month" else str(p_year))
    # The neighbours, for the arrows; none past today.
    if kind == "month":
        prev_p = "%04d-%02d" % ((p_year - 1, 12) if p_month == 1 else (p_year, p_month - 1))
        nxt = "%04d-%02d" % ((p_year + 1, 1) if p_month == 12 else (p_year, p_month + 1))
        next_p = nxt if nxt <= now.strftime("%Y-%m") else None
        other_kind_p = str(p_year)
    else:
        prev_p = str(p_year - 1)
        next_p = str(p_year + 1) if p_year + 1 <= now.year else None
        other_kind_p = "%04d-%02d" % (p_year, now.month if p_year == now.year else 12)
    co = db.func.coalesce
    act = (db.session.query(co(db.func.sum(DailyEntry.hours), 0.0),
                            co(db.func.sum(DailyEntry.trips), 0),
                            co(db.func.sum(DailyEntry.kilometers), 0.0),
                            db.func.count(db.distinct(DailyEntry.vehicle_id)))
           .join(Vehicle, DailyEntry.vehicle_id == Vehicle.id)
           .filter(DailyEntry.date.like(like)))
    if fleet_ids is not None:
        act = act.filter(Vehicle.fleet_id.in_(fleet_ids))
    hours, trips, km, active_vehicles = act.one()

    # Litres into machines this month, from the movements.
    fq_l = (db.session.query(co(db.func.sum(FuelMovement.liters), 0.0))
            .join(Vehicle, FuelMovement.vehicle_id == Vehicle.id)
            .filter(FuelMovement.kind.in_(("distribution", "direct")),
                    FuelMovement.date.like(like)))
    if fleet_ids is not None:
        fq_l = fq_l.filter(Vehicle.fleet_id.in_(fleet_ids))

    # What the citernes hold, and which of them do not add up. A tank under zero
    # or over its capacity is the one thing on this page that needs acting on
    # today, so it is counted here rather than waiting to be found on its page.
    cq = Citerne.query.filter(Citerne.is_active.is_(True))
    if fleet_ids is not None:
        cq = cq.filter(Citerne.fleet_id.in_(fleet_ids))
    citernes = cq.all()
    citerne_stock = sum(c.stock for c in citernes)
    citernes_off = [c for c in citernes if c.stock < 0 or c.stock > c.capacity_liters
                    or c.anomaly]

    stats = {
        "hours": float(hours or 0),
        "trips": int(trips or 0),
        "km": float(km or 0),
        "liters": float(fq_l.scalar() or 0),
        "active_vehicles": int(active_vehicles or 0),
        "vehicles": vq.count(),
        "operators": oq.count(),
        "alerts_open": aq.count(),
        "citernes": len(citernes),
        "citerne_stock": citerne_stock,
        "citernes_off": [c.code for c in citernes_off],
    }

    # Open alerts — newest first, scoped via the vehicle's fleet.
    alq = Alert.query.filter(Alert.status == "open")
    if fleet_ids is not None:
        alq = alq.join(Vehicle, Alert.vehicle_id == Vehicle.id).filter(Vehicle.fleet_id.in_(fleet_ids))
    open_alerts = alq.order_by(Alert.triggered_at.desc()).limit(6).all()

    # Recent daily entries — latest operational activity.
    enq = DailyEntry.query
    if fleet_ids is not None:
        enq = enq.join(Vehicle, DailyEntry.vehicle_id == Vehicle.id).filter(Vehicle.fleet_id.in_(fleet_ids))
    recent_entries = enq.order_by(DailyEntry.date.desc(), DailyEntry.id.desc()).limit(8).all()

    charts = _dashboard_charts(fleet_ids, now, lang, period, kind)

    # The fleet's working state: how many at work, in the workshop, broken,
    # and the down ones by name with how long, the boss's first question.
    fleet_q = vq.filter(Vehicle.is_active.is_(True), Vehicle.deleted_at.is_(None))
    fleet_state = dict(fleet_q.with_entities(Vehicle.status, db.func.count(Vehicle.id))
                       .group_by(Vehicle.status).all())
    down = (fleet_q.filter(Vehicle.status != "active")
            .order_by(Vehicle.status_since.asc().nullsfirst(), Vehicle.code).all())

    return render_template(
        "dashboard.html",
        stats=stats,
        period=period, period_kind=kind, period_label=period_label,
        prev_period=prev_p, next_period=next_p, other_kind_period=other_kind_p,
        fleet_state=fleet_state, down=down,
        open_alerts=open_alerts,
        recent_entries=recent_entries,
        charts=charts,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(_home_url())
    error = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""
        user = User.query.filter_by(username=username).first()
        if user and user.is_active and user.check_password(password):
            login_user(user)
            log_action("LOGIN", "auth", detail="Successful login")
            db.session.commit()
            dest = request.args.get("next")
            if not dest and user.tour_seen_at is None:
                dest = url_for("welcome")  # first login → role-based welcome guide
            return redirect(dest or _home_url())
        # Log the attempt without exposing the user's typed username — the
        # request log + IP suffice for forensics. Avoid leaking that an
        # unknown username was attempted, to prevent username enumeration.
        log_action("LOGIN_FAILED", "auth", detail="Invalid credentials submitted")
        db.session.commit()
        error = get_t().get("auth.invalid_credentials", "Invalid credentials.")
    return render_template("login.html", error=error)


@app.route("/logout")
@login_required
def logout():
    log_action("LOGOUT", "auth")
    db.session.commit()
    logout_user()
    return redirect(url_for("login"))


# ── Ma signature: the stamp and the strokes each person signs with ───────────

STAMP_COMPANY_FALLBACK = "ZONE EQUIPMENT & PIECES"


def _stamp_company():
    name = (_get_setting("company_name", "") or "").strip()
    return (name.upper() if name else STAMP_COMPANY_FALLBACK)[:40]


STAMP_INK = "#2b3f9e"    # the blue of the company's template, lower-case like the picker
# A short row of inks to pick from; the picker also takes any other colour.
STAMP_INKS = [("#2B3F9E", "Bleu"), ("#1F2D6B", "Bleu foncé"), ("#5B2A86", "Violet"),
              ("#B71C1C", "Rouge"), ("#1B5E20", "Vert"), ("#222222", "Noir")]


def clamp_color(value, default=STAMP_INK):
    """#rrggbb, or the default: the stamp's own blue, or for the strokes
    whatever the stamp is inked in."""
    v = (value or "").strip().lower()
    if len(v) == 7 and v[0] == "#" and all(ch in "0123456789abcdef" for ch in v[1:]):
        return v
    return default


SIG_PEN = 1.1           # how much the strokes are thickened on each side, in stamp units
SIG_SHIFT_MAX = 80      # stamp units either way
SIG_SCALE_MIN, SIG_SCALE_MAX = 40, 230   # percent


def clamp_placement(dx, dy, scale):
    """The sliders' values, kept within the stamp."""
    def _int(v, default):
        try:
            return int(v)
        except (TypeError, ValueError):
            return default
    dx = max(-SIG_SHIFT_MAX, min(SIG_SHIFT_MAX, _int(dx, 0)))
    dy = max(-SIG_SHIFT_MAX, min(SIG_SHIFT_MAX, _int(dy, 0)))
    scale = max(SIG_SCALE_MIN, min(SIG_SCALE_MAX, _int(scale, 100)))
    return dx, dy, scale


def _thicken(img, radius_px):
    """The strokes with a bolder pen: a photographed ballpoint line, once
    shrunk onto the stamp, comes out thinner than a pen pressed on paper.
    The radius is in the picture's own pixels, worked out from how far the
    picture is scaled down, so the pen weight on the stamp is the same at
    every size the person picks."""
    from PIL import ImageFilter
    import io
    size = 2 * int(round(radius_px)) + 1
    if size > 1:
        alpha = img.getchannel("A").filter(ImageFilter.MaxFilter(size))
        img = img.copy()
        img.putalpha(alpha)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def stamp_signature_box(user, dx=None, dy=None, scale=None):
    """Where the strokes sit on the stamp: by default centred in the lower
    half of the inner circle, under the middle word, their own aspect kept;
    then shifted and sized as the person set with the sliders. The stamp's
    canvas carries a margin all round, so at full size the strokes run past
    the circle the way a real signature does over a stamp."""
    import base64
    from PIL import Image
    import io
    if not user.signature_png:
        return None
    try:
        img = Image.open(io.BytesIO(user.signature_png)).convert("RGBA")
    except Exception:
        return None
    w, h = img.size
    dx, dy, scale = clamp_placement(user.sig_dx if dx is None else dx,
                                    user.sig_dy if dy is None else dy,
                                    user.sig_scale if scale is None else scale)
    box_w = 200.0
    box_h = box_w * h / w if w else 68
    if box_h > 92:
        box_h, box_w = 92.0, 92.0 * w / h
    box_w, box_h = box_w * scale / 100.0, box_h * scale / 100.0
    return dict(b64=base64.b64encode(_thicken(img, SIG_PEN * w / box_w)).decode("ascii"),
                w=round(box_w, 1), h=round(box_h, 1),
                x=round(150 - box_w / 2 + dx, 1), y=round(204 - box_h / 2 + dy, 1))


# Advance widths of Arial Bold, per 1000 em, for the word in the middle of the
# stamp; a letter not listed counts as a wide one. Liberation Sans Bold, which
# the sheets fall back to, has the same widths.
_LABEL_WIDTHS = {
    "A": 722, "B": 722, "C": 722, "D": 722, "E": 667, "F": 611, "G": 778, "H": 722,
    "I": 278, "J": 556, "K": 722, "L": 611, "M": 833, "N": 722, "O": 778, "P": 667,
    "Q": 778, "R": 722, "S": 667, "T": 611, "U": 722, "V": 667, "W": 944, "X": 667,
    "Y": 667, "Z": 611, "a": 556, "b": 611, "c": 556, "d": 611, "e": 556, "f": 333,
    "g": 611, "h": 611, "i": 278, "j": 278, "k": 556, "l": 278, "m": 889, "n": 611,
    "o": 611, "p": 611, "q": 611, "r": 389, "s": 556, "t": 333, "u": 611, "v": 556,
    "w": 778, "x": 556, "y": 556, "z": 500, " ": 278, "-": 333, "&": 722, ".": 278,
    "/": 278, "'": 238,
}
LABEL_SIZE_MAX, LABEL_SIZE_MIN = 34, 14
STAMP_INNER_R = 98      # the inner circle, as drawn in stamp.svg


def stamp_label_fit(label, y_offset):
    """The word's font size so that it stays inside the inner circle: the
    largest size, up to the usual one, at which its estimated width fits the
    circle's chord at the word's height, with a little air on each side.
    Returns (size, text_length): text_length is the exact width to hold the
    word to when it had to be shrunk, so a font a little wider than
    estimated still fits; None when it fit at full size."""
    import unicodedata
    if not label:
        return LABEL_SIZE_MAX, None

    def width(ch):
        base = unicodedata.normalize("NFD", ch)[0]
        return _LABEL_WIDTHS.get(base, 722 if ch.isupper() else 611)

    em = sum(width(ch) for ch in label) / 1000.0
    chord = 2 * (STAMP_INNER_R ** 2 - y_offset ** 2) ** 0.5
    available = chord - 16
    if em * LABEL_SIZE_MAX <= available:
        return LABEL_SIZE_MAX, None
    size = max(LABEL_SIZE_MIN, int(available / em))
    return size, round(min(available, em * size), 1)


@app.route("/tampon/<int:user_id>.svg")
@login_required
def stamp_svg(user_id):
    """One person's stamp, with their strokes over it, as an SVG image for
    the sheets that carry their signature."""
    user = db.session.get(User, user_id)
    if not user:
        abort(404)
    label = (user.stamp_label or "").strip()
    phone = (user.stamp_phone or user.phone or "").strip()
    color = clamp_color(user.stamp_color)
    sig_color = clamp_color(user.sig_color, color)
    box = stamp_signature_box(user)
    # One's own stamp can be previewed with what is being typed and slid,
    # before it is saved: the page passes it all along, nothing is written.
    if (user.id == current_user.id or current_user.is_super_admin) and any(
            k in request.args for k in ("label", "phone", "dx", "dy", "scale", "color", "sig_color")):
        label = (request.args.get("label") or "").strip()[:40]
        phone = (request.args.get("phone") or "").strip()[:30]
        color = clamp_color(request.args.get("color"))
        sig_color = clamp_color(request.args.get("sig_color"), color)
        box = stamp_signature_box(user, request.args.get("dx"), request.args.get("dy"), request.args.get("scale"))
    label_size, label_length = stamp_label_fit(label, 18 if box else 0)
    svg = render_template("stamp.svg", company=_stamp_company(), phone=phone, label=label,
                          label_size=label_size, label_length=label_length,
                          signature=box, color=color, sig_color=sig_color)
    resp = app.response_class(svg, mimetype="image/svg+xml")
    resp.headers["Cache-Control"] = "private, max-age=60"
    return resp


def user_has_stamp(user):
    """Whether there is anything to print for this person: a word on the
    stamp or a signature."""
    return bool(user and (user.stamp_label or user.signature_png))


def _signature_page(user, back_url=None):
    """The stamp and signature form for one person: the word in the middle,
    the phone on the arc, and a picture of their signature on white paper,
    which the app turns into ink alone. Shared by "Ma signature" and by the
    super admin, who can set up or correct anyone's."""
    from signatures import extract_signature
    error = success = None
    if request.method == "POST":
        user.stamp_label = (request.form.get("stamp_label") or "").strip()[:40] or None
        user.stamp_phone = (request.form.get("stamp_phone") or "").strip()[:30] or None
        user.sig_dx, user.sig_dy, user.sig_scale = clamp_placement(
            request.form.get("sig_dx"), request.form.get("sig_dy"), request.form.get("sig_scale"))
        user.stamp_color = clamp_color(request.form.get("stamp_color"))
        user.sig_color = clamp_color(request.form.get("sig_color"), user.stamp_color)
        if request.form.get("remove_signature"):
            user.signature_png = None
            user.signature_at = None
        f = request.files.get("signature")
        if f and f.filename:
            png = extract_signature(f.read())
            if not png:
                error = "sig.err.unreadable"
            else:
                user.signature_png = png
                user.signature_at = datetime.utcnow()
        if not error:
            detail = "Stamp and signature updated"
            if user.id != current_user.id:
                detail += " by admin for '%s'" % user.username
            log_action("UPDATE", "user", resource_id=user.id, detail=detail)
            db.session.commit()
            success = "sig.saved"
        else:
            db.session.rollback()
    return render_template("my_signature.html", who=user, back_url=back_url, error=error, success=success,
                           inks=STAMP_INKS, ink=clamp_color(user.stamp_color),
                           sig_ink=clamp_color(user.sig_color, clamp_color(user.stamp_color)),
                           has_signature=bool(user.signature_png),
                           stamp_version=int(user.signature_at.timestamp()) if user.signature_at else 0)


@app.route("/ma-signature", methods=["GET", "POST"])
@login_required
def my_signature():
    """Where anyone sets up their own stamp and signature."""
    return _signature_page(current_user)


@app.route("/admin/users/<int:user_id>/signature", methods=["GET", "POST"])
@login_required
@super_admin_required
def user_signature(user_id):
    """The super admin sets up or corrects someone else's stamp and
    signature, from that person's page in the user list."""
    user = db.session.get(User, user_id)
    if not user:
        abort(404)
    return _signature_page(user, back_url=url_for("admin.user_edit", user_id=user.id))


@app.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    """Let any logged-in user change their own password.

    Same shape as batmex_web: translation keys are returned in error/success
    so the template renders the localized message.
    """
    error = success = None
    if request.method == "POST":
        current_pw = request.form.get("current_password", "")
        new_pw     = request.form.get("new_password", "")
        confirm_pw = request.form.get("confirm_password", "")
        if not current_user.check_password(current_pw):
            error = "pw.error.wrong_current"
        elif len(new_pw) < 6:
            error = "pw.error.too_short"
        elif new_pw != confirm_pw:
            error = "pw.error.no_match"
        else:
            current_user.set_password(new_pw)
            log_action("UPDATE", "user", resource_id=current_user.id,
                       detail="Self-service password change")
            db.session.commit()
            success = "pw.success"
    return render_template("change_password.html", error=error, success=success)


@app.route("/healthz")
def healthz():
    """Liveness probe for Docker / load balancer."""
    return jsonify(status="ok"), 200


@app.errorhandler(403)
def _forbidden(_):
    return render_template("error.html", code=403, message=get_t().get("error.forbidden", "Forbidden")), 403


@app.errorhandler(404)
def _not_found(_):
    return render_template("error.html", code=404, message=get_t().get("error.not_found", "Not found")), 404


@app.errorhandler(Exception)
def _server_error(exc):
    """Anything the code did not expect. The half-done transaction is rolled
    back so the next request from this worker starts clean; the traceback,
    the place and the person are written to the error journal under a
    reference the user is shown, so "j'ai eu ERR-7F3A2C" is enough to find
    it. Inside a dialog the same message comes back as a fragment."""
    from werkzeug.exceptions import HTTPException
    if isinstance(exc, HTTPException):
        return exc   # 403, 404, 405...: their own handlers or Flask's default
    import secrets
    import traceback as tb
    from models import ErrorEvent
    ref = "ERR-" + secrets.token_hex(3).upper()
    text = "".join(tb.format_exception(type(exc), exc, exc.__traceback__))
    log.exception("%s %s %s", ref, request.method, request.path)
    try:
        db.session.rollback()
        who = current_user if current_user.is_authenticated else None
        db.session.add(ErrorEvent(
            ref=ref, method=request.method, path=request.full_path.rstrip("?")[:300],
            user_id=who.id if who else None, username=who.username if who else None,
            message=("%s: %s" % (type(exc).__name__, exc))[:300], traceback=text[-20000:],
            form_keys=",".join(sorted(request.form.keys()))[:300] if request.form else None))
        # Ninety days of history is plenty; older rows go.
        cutoff = datetime.utcnow() - timedelta(days=90)
        ErrorEvent.query.filter(ErrorEvent.created_at < cutoff).delete()
        db.session.commit()
    except Exception:          # the journal must never be a second error
        db.session.rollback()
        log.exception("could not record %s", ref)
    t = get_t()
    if is_modal_request():
        return render_template("_error_fragment.html", ref=ref, t=t), 500
    return render_template("error.html", code=500, ref=ref,
                           message=t.get("error.server", "Something went wrong on our side.")), 500


# ── CLI bootstrap commands ───────────────────────────────────────────────────


# Master permission list — seeded into the `permissions` table.
# Format: (key, label_en, category, resource, action)
PERMISSIONS_CATALOG = [
    # Dashboard
    ("dashboard.view", "View dashboard", "Dashboard", "dashboard", "view"),
    # Vehicles
    ("vehicle.view",   "View vehicles",   "Vehicles", "vehicle", "view"),
    ("vehicle.create", "Create vehicle",  "Vehicles", "vehicle", "create"),
    ("vehicle.edit",   "Edit vehicle",    "Vehicles", "vehicle", "edit"),
    ("vehicle.delete", "Delete vehicle",  "Vehicles", "vehicle", "delete"),
    # Operators (drivers)
    ("operator.view",   "View operators",   "Operators", "operator", "view"),
    ("operator.create", "Create operator",  "Operators", "operator", "create"),
    ("operator.edit",   "Edit operator",    "Operators", "operator", "edit"),
    ("operator.delete", "Delete operator",  "Operators", "operator", "delete"),
    # Daily entries
    ("entry.view",   "View daily entries",   "Entries", "entry", "view"),
    ("entry.create", "Log daily entry",      "Entries", "entry", "create"),
    ("entry.edit",   "Edit daily entry",     "Entries", "entry", "edit"),
    ("entry.delete", "Delete daily entry",   "Entries", "entry", "delete"),
    # Maintenance
    ("maintenance_record.view",   "View maintenance records",   "Maintenance", "maintenance_record", "view"),
    ("maintenance_record.create", "Log maintenance",            "Maintenance", "maintenance_record", "create"),
    ("maintenance_record.edit",   "Edit maintenance record",    "Maintenance", "maintenance_record", "edit"),
    ("maintenance_record.delete", "Delete maintenance record",  "Maintenance", "maintenance_record", "delete"),
    ("maintenance_rule.view",   "View maintenance rules",   "Maintenance", "maintenance_rule", "view"),
    ("maintenance_rule.create", "Create maintenance rule",  "Maintenance", "maintenance_rule", "create"),
    ("maintenance_rule.edit",   "Edit maintenance rule",    "Maintenance", "maintenance_rule", "edit"),
    ("maintenance_rule.delete", "Delete maintenance rule",  "Maintenance", "maintenance_rule", "delete"),
    # Alerts
    ("alert.view",    "View alerts",   "Alerts", "alert", "view"),
    ("alert.resolve", "Resolve alert", "Alerts", "alert", "resolve"),
    ("alert.dismiss", "Dismiss alert", "Alerts", "alert", "dismiss"),
    # Expenses
    ("expense.view",   "View expenses",   "Expenses", "expense", "view"),
    ("expense.create", "Log expense",     "Expenses", "expense", "create"),
    ("expense.edit",   "Edit expense",    "Expenses", "expense", "edit"),
    ("expense.delete", "Delete expense",  "Expenses", "expense", "delete"),
    # Carburant (fuel tankers / distribution)
    ("carburant.view",   "View fuel & citernes",    "Carburant", "carburant", "view"),
    ("carburant.create", "Log a fuel distribution", "Carburant", "carburant", "create"),
    ("carburant.manage", "Manage citernes",         "Carburant", "carburant", "manage"),
    # Stock (workshop parts store). Issuing parts on a service rides on the
    # maintenance_record permission — the storekeeper and the mechanic differ.
    ("stock.view",   "View parts stock",  "Stock", "stock", "view"),
    ("stock.manage", "Manage parts stock", "Stock", "stock", "manage"),
    # The purchase orders: suppliers and prices. A storekeeper asks for parts
    # and receives them from the store's own page without it.
    ("purchase_order.view", "View purchase orders", "Stock", "purchase_order", "view"),
    # Insights (analyse)
    ("insights.view", "View insights", "Insights", "insights", "view"),
    # Reports
    ("report.view",       "View reports",            "Reports", "report", "view"),
    # Key kept as-is (it is seeded into the DB and granted to roles); the PDF
    # export it was named for is now a browser print view.
    ("report.export_pdf", "Print / export reports",   "Reports", "report", "export"),
    # Personnel (the seed of an HR module). Creating someone also lets you
    # keep the list of positions they hold.
    ("staff.view",   "View staff",   "Staff", "staff", "view"),
    ("staff.create", "Add staff",    "Staff", "staff", "create"),
    ("staff.edit",   "Edit staff",   "Staff", "staff", "edit"),
    ("staff.delete", "Delete staff", "Staff", "staff", "delete"),
    # The month's pay: view reads the salary lists and payslips of everyone;
    # manage prepares a month and closes it (or submits it, once a role holds
    # the "approves_payroll" box).
    ("payroll.view",   "View payroll",    "Payroll", "payroll", "view"),
    ("payroll.manage", "Prepare payroll", "Payroll", "payroll", "manage"),
    # Factures fournisseurs (bills the company owes). Managing the supplier
    # list rides on "create": whoever files a bill is whoever names who sent it.
    ("supplier_invoice.view",   "View supplier invoices",   "Supplier invoices", "supplier_invoice", "view"),
    ("supplier_invoice.create", "Log supplier invoice",     "Supplier invoices", "supplier_invoice", "create"),
    ("supplier_invoice.edit",   "Edit supplier invoice",    "Supplier invoices", "supplier_invoice", "edit"),
    ("supplier_invoice.delete", "Delete supplier invoice",  "Supplier invoices", "supplier_invoice", "delete"),
    # Bringing the old supplier ledger in from Excel: it creates suppliers
    # and their soldes antérieurs, so it is given apart, to the comptable.
    ("supplier_import.manage",  "Import the supplier ledger (Excel)", "Supplier invoices", "supplier_import", "manage"),
    ("invoicing.manage",        "Manage clients and rates", "Invoicing",         "invoicing",        "manage"),
    # Invoicing (facturation)
    ("invoicing.view", "View invoicing", "Invoicing", "invoicing", "view"),
    # Accounting: the plan and the journal. View reads and exports; manage
    # keeps the plan (accounts used, the company's own) and codes lines from
    # the journal, and sets the accounts of the purses and of the till.
    ("accounting.view",   "View the chart of accounts and the journal", "Accounting", "accounting", "view"),
    ("accounting.manage", "Keep the chart and code the journal",        "Accounting", "accounting", "manage"),
    # Admin (super admin only — these aren't exposed in the role grid, just here for documentation)
    ("admin.users",      "Manage users",      "Administration", "admin", "users"),
    ("admin.fleets",     "Manage fleets",     "Administration", "admin", "fleets"),
    ("admin.roles",      "Manage roles",      "Administration", "admin", "roles"),
    ("admin.categories", "Manage categories", "Administration", "admin", "categories"),
    ("admin.settings",   "Manage settings",   "Administration", "admin", "settings"),
]


# Default vehicle categories — seeded into vehicle_categories.
# Format: (code, label_en, label_fr, unit_type, default_l_per_unit, default_cost_per_unit, sort_order)
# (code, label, label_fr, tracking, baseline, cost, sort_order)
# tracking: "trips" | "hours" | "hours_index"; unit_type is derived from it.
# The baseline stays None on purpose: a reference consumption is meant to be
# derived from the fleet's own logged activity once a few months have run, and
# a seeded guess would quietly drive the fuel analysis in the meantime.
DEFAULT_CATEGORIES = [
    ("BUS",         "Bus",             "Bus",                "trips",        None,  None,  1),
    ("MINIBUS",     "Minibus",         "Minibus",            "trips",        None,  None,  2),
    ("NAVETTE",     "Shuttle",         "Navette",            "trips",        None,  None,  3),
    ("CAMION_TSF",  "TSF Truck",       "Camion TSF",         "hours",        None,  None,  4),
    ("MACHINE_TSF", "TSF Machine",     "Machine TSF",        "hours_index",  None,  None,  5),
    ("CITERNE",     "Water tanker",    "Citerne à eau",      "trips",        None,  None,  6),
    ("SERVICE",     "Service vehicle", "Véhicule de service", "trips",       None,  None,  7),
    ("AUTRE",       "Other",           "Autre",              "trips",        None,  None,  8),
]


# Default app settings.
DEFAULT_SETTINGS = [
    ("grace_period_minutes", "15", "Grace period for self-corrections (minutes)", "approval"),
    ("currency",             "GNF", "Default currency",                            "general"),
    ("default_lang",         "fr",  "Default language",                            "general"),
]

# What the printed client invoice says about the company, as it stands on the
# bills the company sends today. Filled in once where nothing was set, and
# edited from Facturation > Paramètres afterwards -- never overwritten here.
# The category keeps them off the Administration page; they are the invoicing
# page's own.
INVOICE_SETTING_DEFAULTS = [
    ("company_name",    "ZONE Équipements & Pièces"),
    ("company_address", "Immeuble École Française" + chr(10) + "Kipé / C. Ratoma / Conakry"),
    ("company_phone",   "622 60 81 00"),
    ("company_email",   "zepguinee@gmail.com"),
    ("company_website", "www.zoneequipement.com"),
    ("company_nif",     "284392826"),
    ("company_rccm",    "GC-KAL/047.985A/2013"),
    ("bank_details",    "BSIC" + chr(10) + "RIB 013-014-0100084827-71"),
    ("payment_terms",   "Paiement sous 2 semaines"),
    ("tax_mention",     ""),
    ("invoice_footer",  ""),
]


# The units the store starts with. Their codes are what parts already carry,
# so an existing database keeps counting the same way; the names are the
# store's to change.
DEFAULT_PART_UNITS = [("piece", "pièce"), ("litre", "litre"), ("kg", "kg"), ("set", "jeu")]


def _seed_part_units_data():
    """Write each starter unit the table does not have yet. Idempotent: a
    unit renamed or archived by the store is never touched."""
    from models import PartUnit
    added = 0
    for order, (code, name) in enumerate(DEFAULT_PART_UNITS):
        if not PartUnit.query.filter_by(code=code).first():
            db.session.add(PartUnit(code=code, name=name, sort_order=order))
            added += 1
    db.session.commit()
    return added


def _seed_invoice_settings_data():
    """Write each invoice setting that does not exist yet, with what the
    company's current bills say. Idempotent: a value someone changed on the
    Facturation page is never touched. Returns how many were added."""
    added = 0
    for key, value in INVOICE_SETTING_DEFAULTS:
        if not db.session.get(AppSetting, key):
            db.session.add(AppSetting(key=key, value=value, label=key, category="facturation"))
            added += 1
    db.session.commit()
    return added


# ── Shared seed helpers (called by both `flask seed` and the per-step CLI cmds) ─

# Map role slug → (name, can_approve, list of permission keys)
SYSTEM_ROLES = {
    "fleet_manager": ("Fleet Manager",  True, [
        "dashboard.view",
        "vehicle.view", "vehicle.create", "vehicle.edit", "vehicle.delete",
        "operator.view", "operator.create", "operator.edit", "operator.delete",
        "entry.view", "entry.create", "entry.edit", "entry.delete",
        "maintenance_record.view", "maintenance_record.create", "maintenance_record.edit", "maintenance_record.delete",
        "maintenance_rule.view", "maintenance_rule.create", "maintenance_rule.edit", "maintenance_rule.delete",
        "alert.view", "alert.resolve", "alert.dismiss",
        "expense.view", "expense.create", "expense.edit", "expense.delete",
        "supplier_invoice.view", "supplier_invoice.create", "supplier_invoice.edit", "supplier_invoice.delete",
        "staff.view", "staff.create", "staff.edit", "staff.delete",
        "carburant.view", "carburant.create", "carburant.manage",
        "stock.view", "stock.manage", "purchase_order.view",
        "insights.view", "report.view", "report.export_pdf",
        "invoicing.view", "invoicing.manage",
    ]),
    "supervisor":    ("Supervisor",      False, [
        "dashboard.view",
        "vehicle.view",
        "operator.view",
        "entry.view", "entry.create", "entry.edit",
        "maintenance_record.view", "maintenance_record.create",
        "alert.view", "alert.resolve",
        "expense.view", "expense.create",
        "supplier_invoice.view", "supplier_invoice.create",
        "staff.view",
        "insights.view", "report.view",
    ]),
    "inspector":     ("Inspector",       False, [
        "dashboard.view",
        "vehicle.view",
        "operator.view",
        "entry.view",
        "maintenance_record.view", "maintenance_rule.view",
        "alert.view",
        "expense.view",
        "supplier_invoice.view",
        "staff.view",
        "insights.view", "report.view",
    ]),
    "external":      ("External",        False, [
        "dashboard.view",
        "vehicle.view",
        "operator.view",
        "entry.view",
        "report.view",
    ]),
}


# Deleting a system role has to survive the next boot: entrypoint.sh runs
# `flask seed` every start, which would otherwise re-create it. Deleted slugs
# are remembered here (category "internal", so /admin/settings ignores them).
SYSTEM_ROLES_TOMBSTONE = "deleted_system_roles"


def tombstoned_system_roles():
    """Slugs of system roles an admin deleted — never re-seed these."""
    row = db.session.get(AppSetting, SYSTEM_ROLES_TOMBSTONE)
    return {s for s in (row.value or "").split(",") if s} if row else set()


def tombstone_system_role(slug):
    """Remember that this system role was deleted on purpose. Caller commits."""
    row = db.session.get(AppSetting, SYSTEM_ROLES_TOMBSTONE)
    slugs = tombstoned_system_roles() | {slug}
    if row:
        row.value = ",".join(sorted(slugs))
    else:
        db.session.add(AppSetting(
            key=SYSTEM_ROLES_TOMBSTONE, value=slug, category="internal",
            label="System roles deleted by an admin (not re-seeded)"))


def _seed_system_roles_data():
    """Insert any missing system roles + their RolePermission rows. Idempotent.
    Never overwrites existing role config — admins can re-tune permissions
    via the UI without losing their changes on next deploy, and roles they
    deleted outright stay deleted.
    """
    created = 0
    deleted = tombstoned_system_roles()
    for slug, (name, can_approve, perm_keys) in SYSTEM_ROLES.items():
        if slug in deleted or Role.query.filter_by(slug=slug).first():
            continue
        role = Role(name=name, slug=slug, is_system=True, can_approve=can_approve)
        db.session.add(role)
        db.session.flush()
        for key in perm_keys:
            p = Permission.query.filter_by(key=key).first()
            if p:
                db.session.add(RolePermission(role_id=role.id, permission_id=p.id, requires_approval=False))
        created += 1
    db.session.commit()
    return created


# Marks that the starter categories have been laid down once, so a redeploy
# never re-asserts them.
CATEGORIES_SEEDED_KEY = "categories_seeded"


def _seed_default_categories_data(force=False):
    """Lay down the starter vehicle categories once, and ensure app settings.

    The categories are a starting point, not a specification. `flask seed` runs
    on every deploy, so re-adding each missing default meant a category the
    admin had deliberately deleted came back on the next restart — silently,
    and with no way to make it stick.

    A marker setting records that the bootstrap happened. An existing database
    that already holds categories counts as bootstrapped too, so upgrading does
    not hand back what was already removed.

    App settings are different: they are configuration the app needs in order
    to boot, so a missing one is still filled in on every run.
    """
    for key, value, label, category in DEFAULT_SETTINGS:
        if not db.session.get(AppSetting, key):
            db.session.add(AppSetting(key=key, value=value, label=label, category=category))

    done = (db.session.get(AppSetting, CATEGORIES_SEEDED_KEY) is not None
            or VehicleCategory.query.first() is not None)
    if done and not force:
        if not db.session.get(AppSetting, CATEGORIES_SEEDED_KEY):
            db.session.add(AppSetting(key=CATEGORIES_SEEDED_KEY, value="1",
                                      label="Starter categories already in place",
                                      category="system"))
        db.session.commit()
        return 0

    added = 0
    for code, label, label_fr, tracking, baseline, cost, order in DEFAULT_CATEGORIES:
        if not VehicleCategory.query.filter_by(code=code).first():
            db.session.add(VehicleCategory(
                code=code, label=label, label_fr=label_fr,
                tracking=tracking, unit_type=("trips" if tracking == "trips" else "hours"),
                default_baseline_l_per_unit=baseline, default_cost_per_unit=cost,
                sort_order=order,
            ))
            added += 1
    if not db.session.get(AppSetting, CATEGORIES_SEEDED_KEY):
        db.session.add(AppSetting(key=CATEGORIES_SEEDED_KEY, value="1",
                                  label="Starter categories inserted",
                                  category="system"))
    db.session.commit()
    return added


@app.cli.command("seed-permissions")
def seed_permissions_cmd():
    """Insert the master permission catalogue. Idempotent."""
    added = 0
    for key, label, category, resource, action in PERMISSIONS_CATALOG:
        if not Permission.query.filter_by(key=key).first():
            db.session.add(Permission(key=key, label=label, category=category,
                                      resource=resource, action=action))
            added += 1
    db.session.commit()
    click.echo(f"Permissions: {added} added, {len(PERMISSIONS_CATALOG)} total in catalogue.")


@app.cli.command("seed-default-categories")
@click.option("--force", is_flag=True,
              help="re-add missing starter categories even once bootstrapped")
def seed_default_categories_cmd(force):
    """Seed the starter vehicle categories + app settings.

    Deploys no longer do this past the first run, so a deleted category stays
    deleted. Use --force to deliberately pull the missing ones back.
    """
    added = _seed_default_categories_data(force=force)
    click.echo(f"Categories: {added} added. Default settings ensured.")


@app.cli.command("seed-system-roles")
def seed_system_roles_cmd():
    """Seed the system roles: Fleet Manager, Supervisor, Inspector, External.

    Idempotent — never overwrites custom role configuration. If a system
    role already exists, its permissions are NOT reset (so admins can tune
    them and not have the tuning blown away on next deploy).
    """
    created = _seed_system_roles_data()
    click.echo(f"System roles: {created} created (idempotent — existing ones left untouched).")
    gone = tombstoned_system_roles()
    if gone:
        click.echo("  not re-seeded (deleted by an admin): " + ", ".join(sorted(gone)))
        click.echo("  run `flask restore-system-roles` to bring them back.")


@app.cli.command("restore-system-roles")
def restore_system_roles_cmd():
    """Undo system-role deletions: forget the tombstones and re-seed them.

    The escape hatch for `flask seed` deliberately not re-creating a system
    role an admin deleted from /admin/roles.
    """
    row = db.session.get(AppSetting, SYSTEM_ROLES_TOMBSTONE)
    gone = tombstoned_system_roles()
    if not gone:
        click.echo("Nothing to restore — no system role has been deleted.")
        return
    db.session.delete(row)
    db.session.commit()
    created = _seed_system_roles_data()
    click.echo(f"Restored {created} system role(s): {', '.join(sorted(gone))}")


def _seed_super_admin_from_env():
    """Create the single super admin from ADMIN_USERNAME / ADMIN_PASSWORD env
    vars if no super admin exists yet. Idempotent: silently no-ops on
    redeploys where the super admin row is already there.

    Refuses to start if a brand-new install lacks ADMIN_PASSWORD — better
    to fail loud than to leave the app without an admin.
    """
    if User.query.filter_by(is_super_admin=True).first():
        return False  # already bootstrapped

    username = os.environ.get("ADMIN_USERNAME", "admin").strip().lower()
    password = os.environ.get("ADMIN_PASSWORD", "").strip()
    if not password:
        raise RuntimeError(
            "ADMIN_PASSWORD environment variable is required to bootstrap the super admin."
        )
    if User.query.filter_by(username=username).first():
        raise RuntimeError(
            f"A user with username '{username}' already exists but is not the super admin."
        )
    email = (os.environ.get("ADMIN_EMAIL") or "").strip() or None
    full_name = os.environ.get("ADMIN_FULL_NAME", "Super Admin")

    u = User(
        username=username, full_name=full_name, email=(email.lower() if email else None),
        is_super_admin=True, lang=os.environ.get("APP_DEFAULT_LANG", "fr"),
    )
    u.set_password(password)
    db.session.add(u)
    db.session.commit()
    return True


PLAN_COMPTABLE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "data", "plan_comptable_syscohada.csv")


def _seed_plan_comptable_data():
    """Insert every SYSCOHADA account the table does not have yet, from the
    data file. Idempotent: an account already there -- standard or the
    company's own -- is left exactly as it is, label and all. Returns how many
    were added."""
    from models import LedgerAccount
    import csv
    with open(PLAN_COMPTABLE_FILE, encoding="utf-8") as f:
        rows = [(r["code"].strip(), r["libelle"].strip())
                for r in csv.DictReader(f, delimiter=";") if r.get("code")]
    codes = {c for c, _ in rows}
    have = {r[0] for r in db.session.query(LedgerAccount.code).all()}
    added = 0
    for code, label in rows:
        if code in have:
            continue
        parent = next((code[:n] for n in range(len(code) - 1, 0, -1) if code[:n] in codes), None)
        db.session.add(LedgerAccount(code=code, label=label, klass=int(code[0]),
                                     parent_code=parent, is_standard=True))
        added += 1
    db.session.commit()
    return added


@app.cli.command("seed-plan-comptable")
def seed_plan_comptable_cmd():
    """Load the SYSCOHADA révisé chart of accounts. Idempotent."""
    added = _seed_plan_comptable_data()
    click.echo(f"  plan comptable: {added} accounts added")


@app.cli.command("seed")
def seed_cmd():
    """Bootstrap the whole app: permissions, system roles, default categories,
    settings, and the single super admin from env vars.

    All steps are idempotent — safe to re-run on every deploy.
    """
    # 1. Permissions catalog
    added = 0
    for key, label, category, resource, action in PERMISSIONS_CATALOG:
        if not Permission.query.filter_by(key=key).first():
            db.session.add(Permission(key=key, label=label, category=category,
                                      resource=resource, action=action))
            added += 1
    db.session.commit()
    click.echo(f"  permissions: {added} added, {len(PERMISSIONS_CATALOG)} in catalog")

    # 2. System roles
    role_count = _seed_system_roles_data()
    click.echo(f"  system roles: {role_count} created (existing left untouched)")

    # 3. Default vehicle categories + app settings
    cats_added = _seed_default_categories_data()
    click.echo(f"  categories: {cats_added} added; app settings ensured")

    # 4. Super admin from env vars
    created = _seed_super_admin_from_env()
    if created:
        click.echo(f"  super admin: created from ADMIN_USERNAME env var")
    else:
        click.echo(f"  super admin: already exists, skipped")

    # 5. The chart of accounts, for the Finance section
    added = _seed_plan_comptable_data()
    click.echo(f"  plan comptable: {added} accounts added")

    # 6. What the printed client invoice says about the company
    added = _seed_invoice_settings_data()
    click.echo(f"  invoice settings: {added} added")

    # 7. The units the store counts in
    added = _seed_part_units_data()
    click.echo(f"  part units: {added} added")

    # 8. The app creates no supplier account: the comptable associates one on
    #    the supplier's form. This codes the settlements recorded before he
    #    did. Safe to run on every boot.
    from ledger import attach_existing_purses, attach_existing_suppliers
    attached, coded = attach_existing_suppliers()
    click.echo(f"  suppliers: {coded} settlements coded to their account")
    #    ...and the purses, and the till itself, and the clients.
    attached = attach_existing_purses()
    click.echo(f"  purses on the plan: {attached} attached")
    from ledger import attach_existing_clients
    attached, coded = attach_existing_clients()
    click.echo(f"  clients on the plan: {attached} attached, {coded} receipts coded")

    click.echo("Seed complete.")


@app.cli.command("seed-super-admin")
@click.option("--username", required=True, help="login username (no spaces, case-insensitive)")
@click.option("--password", required=True)
@click.option("--full-name", default="Super Admin")
@click.option("--email", default=None, help="optional, for password reset and notifications")
def seed_super_admin_cmd(username, password, full_name, email):
    """Create the single super admin user via CLI flags.

    Use this when you don't want to put credentials in .env (e.g. on a
    shared box). Refuses if one already exists.
    """
    if User.query.filter_by(is_super_admin=True).first():
        click.echo("A super admin already exists.", err=True)
        click.echo("Use `flask reset-super-admin-password` or transfer via SQL.", err=True)
        raise SystemExit(1)
    username = username.strip().lower()
    if User.query.filter_by(username=username).first():
        click.echo(f"A user with username '{username}' already exists.", err=True)
        raise SystemExit(1)
    u = User(
        username=username, full_name=full_name,
        email=(email.strip().lower() if email else None),
        is_super_admin=True, lang=os.environ.get("APP_DEFAULT_LANG", "fr"),
    )
    u.set_password(password)
    db.session.add(u)
    db.session.commit()
    click.echo(f"Super admin created: {username}")


@app.cli.command("reset-super-admin-password")
@click.option("--password", required=True)
def reset_super_admin_password_cmd(password):
    """Reset the super admin's password (recovery)."""
    u = User.query.filter_by(is_super_admin=True).first()
    if not u:
        click.echo("No super admin found. Use seed-super-admin first.", err=True)
        raise SystemExit(1)
    u.set_password(password)
    db.session.commit()
    click.echo(f"Super admin password reset for {u.username}.")


# Hard cap: the primary admin + one more (e.g. the client's manager). No more.
MAX_SUPER_ADMINS = 2


@app.cli.command("grant-super-admin")
@click.option("--username", required=True, help="existing user to promote")
def grant_super_admin_cmd(username):
    """Promote an existing user to super admin (e.g. a backup admin account).

    Create the account first via Administration → Users, then promote it here.
    """
    uname = username.strip().lower()
    u = User.query.filter_by(username=uname).first()
    if not u:
        click.echo(f"No user '{uname}'. Create the account first, then promote it.", err=True)
        raise SystemExit(1)
    if u.is_super_admin:
        click.echo(f"'{uname}' is already a super admin.")
        return
    if User.query.filter_by(is_super_admin=True).count() >= MAX_SUPER_ADMINS:
        click.echo(f"Refusing: the maximum of {MAX_SUPER_ADMINS} super admins is already reached. "
                   "Revoke one first.", err=True)
        raise SystemExit(1)
    u.is_super_admin = True
    db.session.commit()
    click.echo(f"'{uname}' is now a super admin.")


@app.cli.command("revoke-super-admin")
@click.option("--username", required=True, help="super admin to demote")
def revoke_super_admin_cmd(username):
    """Remove super-admin status from a user. Refuses to remove the last one.

    The demoted user keeps their account but reverts to a normal user — assign
    them a role per fleet in Administration → Users if they still need access.
    """
    uname = username.strip().lower()
    u = User.query.filter_by(username=uname).first()
    if not u or not u.is_super_admin:
        click.echo(f"'{uname}' is not a super admin.", err=True)
        raise SystemExit(1)
    primary = os.environ.get("ADMIN_USERNAME", "admin").strip().lower()
    if uname == primary:
        click.echo(f"Refusing: '{uname}' is the primary super admin and is permanently protected.", err=True)
        raise SystemExit(1)
    if User.query.filter_by(is_super_admin=True).count() <= 1:
        click.echo("Refusing: this is the last super admin. Promote another account first.", err=True)
        raise SystemExit(1)
    u.is_super_admin = False
    db.session.commit()
    click.echo(f"'{uname}' is no longer a super admin.")


@app.cli.command("grant-fleet")
@click.option("--user",  required=True, help="username of the user")
@click.option("--fleet", required=True, help="slug of the fleet")
@click.option("--role",  required=True, help="name or slug of the role")
def grant_fleet_cmd(user, fleet, role):
    """Break-glass: assign a fleet/role to a user from the CLI."""
    u = User.query.filter_by(username=user.lower()).first()
    f = Fleet.query.filter_by(slug=fleet).first()
    r = Role.query.filter_by(slug=role).first() or Role.query.filter_by(name=role).first()
    if not u or not f or not r:
        click.echo(f"Lookup failed: user={bool(u)} fleet={bool(f)} role={bool(r)}", err=True)
        raise SystemExit(1)
    uf = UserFleet.query.filter_by(user_id=u.id, fleet_id=f.id).first()
    if uf:
        uf.role_id = r.id
        action = "Updated"
    else:
        db.session.add(UserFleet(user_id=u.id, fleet_id=f.id, role_id=r.id))
        action = "Created"
    db.session.commit()
    click.echo(f"{action}: {u.username} → {f.name} as {r.name}")


# Demo fleets: (name, slug, [category codes]). Categories must already be seeded.
DEMO_FLEETS = [
    ("Zone Nord", "zone-nord", ["BUS", "NAVETTE", "SERVICE"]),
    ("Zone Sud",  "zone-sud",  ["CAMION_TSF", "MACHINE_TSF", "CITERNE"]),
]

# Demo vehicles: (code, category code, fleet slug, fuel factor, idle?).
# fuel factor scales consumption vs. baseline so Insights has a story:
# 1.3 = 30% over (loss), 0.8 = under, ~1.0 = normal. idle = no recent entries.
DEMO_VEHICLES = [
    ("BUS-01",     "BUS",         "zone-nord", 1.32, False),
    ("BUS-02",     "BUS",         "zone-nord", 1.04, False),
    ("NAV-07",     "NAVETTE",     "zone-nord", 0.82, False),
    ("SRV-01",     "SERVICE",     "zone-nord", 1.00, True),
    ("CAM-TSF-03", "CAMION_TSF",  "zone-sud",  1.06, False),
    ("MAC-TSF-01", "MACHINE_TSF", "zone-sud",  0.97, False),
    ("CIT-05",     "CITERNE",     "zone-sud",  1.10, False),
]

DEMO_OPERATORS = {
    "zone-nord": ["Mamadou Diallo", "Aïssatou Bah", "Ousmane Camara"],
    "zone-sud":  ["Saïkou Barry", "Fatoumata Sow", "Ibrahima Touré"],
}

FUEL_PRICE_GNF = 13_000  # per liter


@app.cli.command("seed-demo")
@click.option("--days", default=80, help="how many past days of activity to generate")
@click.option("--force", is_flag=True, help="proceed even if demo data already exists")
def seed_demo_cmd(days, force):
    """Populate realistic operational demo data (fleets, vehicles, operators,
    daily entries, fuel/other expenses, maintenance rules + records, alerts).

    Built so the dashboard and Insights tell a story: one vehicle consistently
    over its fuel baseline (loss), one under, one idle, plus open alerts and
    six months of spend. Idempotent on stable keys (fleet slug, vehicle code,
    operator name); safe to re-run, but new dated rows accumulate, so use a
    fresh DB for a clean demo.
    """
    import random
    from datetime import date, timedelta
    rng = random.Random(42)  # deterministic

    if Vehicle.query.first() and not force:
        click.echo("Vehicles already exist. Re-run with --force to add demo data anyway.", err=True)
        raise SystemExit(1)

    _seed_default_categories_data()
    cats = {c.code: c for c in VehicleCategory.query.all()}
    if not cats:
        click.echo("No vehicle categories found — run `flask seed` first.", err=True)
        raise SystemExit(1)

    # Fleets
    fleets = {}
    for name, slug, cat_codes in DEMO_FLEETS:
        f = Fleet.query.filter_by(slug=slug).first()
        if not f:
            f = Fleet(name=name, slug=slug, categories=cat_codes)
            db.session.add(f)
        fleets[slug] = f
    db.session.flush()

    # Operators
    for slug, names in DEMO_OPERATORS.items():
        for nm in names:
            person = Staff.query.filter_by(last_name=nm, first_name=None).first()
            if person is None:
                person = Staff(last_name=nm, kind="employee")
                db.session.add(person)
                db.session.flush()
            if not Operator.query.filter_by(fleet_id=fleets[slug].id, staff_id=person.id).first():
                db.session.add(Operator(fleet_id=fleets[slug].id, staff_id=person.id, is_active=True))
    db.session.flush()
    ops_by_fleet = {
        slug: [(o.name, o.staff_id) for o in Operator.query.filter_by(fleet_id=fleets[slug].id).all()]
        for slug in fleets
    }
    # First operator of each fleet — used as the vehicles' default driver.
    first_op = {
        slug: Operator.query.filter_by(fleet_id=fleets[slug].id).order_by(Operator.id).first()
        for slug in fleets
    }

    # Vehicles
    vehicles = {}
    for code, cat_code, slug, factor, idle in DEMO_VEHICLES:
        v = Vehicle.query.filter_by(code=code).first()
        if not v:
            v = Vehicle(code=code, category_id=cats[cat_code].id, fleet_id=fleets[slug].id, is_active=True,
                        default_operator_id=(first_op[slug].id if first_op.get(slug) else None))
            db.session.add(v)
        vehicles[code] = (v, cat_code, slug, factor, idle)
    db.session.flush()

    today = date.today()
    start = today - timedelta(days=days)

    # Daily entries + running cumulative; tally units & km per (vehicle, month).
    units_vm, km_vm = {}, {}
    cum_km, cum_h, meter = {}, {}, {}
    for code, (v, cat_code, slug, factor, idle) in vehicles.items():
        cat = cats[cat_code]
        cum_km[code] = 0.0
        cum_h[code] = 0.0
        meter[code] = float(rng.randint(800, 2500))  # hour-meter base for index machines
        d = start
        while d <= today:
            # SRV-01 (idle) stops logging 22 days ago; everyone skips ~weekends/random days.
            recent_cut = today - timedelta(days=22)
            skip = (idle and d > recent_cut) or rng.random() < 0.25
            if not skip:
                ym = d.strftime("%Y-%m")
                op, op_id = rng.choice(ops_by_fleet[slug]) if ops_by_fleet[slug] else (None, None)
                km = round(rng.uniform(40, 120) if cat.unit_type == "trips" else rng.uniform(0, 30), 0)
                cum_km[code] += km
                trips = hours = index_start = index_end = None
                if cat.unit_type == "trips":
                    trips = rng.randint(4, 16)
                    units_vm[(code, ym)] = units_vm.get((code, ym), 0) + trips
                else:
                    hours = round(rng.uniform(5, 11), 1)
                    if cat.tracking == "hours_index":
                        index_start = round(meter[code], 1)
                        index_end = round(meter[code] + hours, 1)
                        meter[code] = index_end
                    cum_h[code] += hours
                    units_vm[(code, ym)] = units_vm.get((code, ym), 0) + hours
                km_vm[(code, ym)] = km_vm.get((code, ym), 0) + km
                db.session.add(DailyEntry(
                    vehicle_id=v.id, date=d.strftime("%Y-%m-%d"),
                    trips=trips, hours=hours, kilometers=km,
                    index_start=index_start, index_end=index_end,
                    cumulative_km=round(cum_km[code], 1),
                    cumulative_hours=round(cum_h[code], 1) if cat.unit_type == "hours" else None,
                    operator=op, driver_id=op_id,
                ))
            d += timedelta(days=1)
    db.session.flush()

    # Fuel expenses — one per (vehicle, month), coherent with logged activity,
    # scaled by the vehicle's fuel factor so Insights variance is meaningful.
    for code, (v, cat_code, slug, factor, idle) in vehicles.items():
        baseline = cats[cat_code].default_baseline_l_per_unit or 10.0
        months = sorted({ym for (c, ym) in units_vm if c == code})
        for ym in months:
            units = units_vm[(code, ym)]
            liters = round(units * baseline * factor * rng.uniform(0.96, 1.04), 0)
            if liters <= 0:
                continue
            db.session.add(Expense(
                vehicle_id=v.id, fleet_id=v.fleet_id, category="fuel",
                date=ym + "-08", amount=int(liters * FUEL_PRICE_GNF), liters=liters,
                supplier="Total Énergies",
            ))

    # A few non-fuel expenses this month for the cost split.
    this_month = today.strftime("%Y-%m")
    extra = [
        ("BUS-01",     "autre",     1_500_000, "Assurance trimestrielle"),
        ("CAM-TSF-03", "accident",    900_000, "Pare-brise remplacé"),
        ("NAV-07",     "lavage",      150_000, None),
        ("CIT-05",     "autre",       300_000, "Frais de mission"),
    ]
    for code, cat_c, amt, desc in extra:
        v = vehicles[code][0]
        db.session.add(Expense(
            vehicle_id=v.id, fleet_id=v.fleet_id, category=cat_c,
            date=this_month + "-12", amount=amt, description=desc,
        ))

    # Maintenance rules
    rules = {}
    rule_specs = [
        ("Vidange 5000 km", "km_recurring",    5000, "warning",  "zone-nord", "oil_change"),
        ("Révision 250 h",  "hours_recurring",  250, "critical", "zone-sud",  "inspection"),
    ]
    for name, rtype, interval, sev, slug, stype in rule_specs:
        r = MaintenanceRule.query.filter_by(name=name).first()
        if not r:
            r = MaintenanceRule(name=name, type=rtype, interval=interval, severity=sev,
                                fleet_id=fleets[slug].id, service_type=stype, is_active=True)
            db.session.add(r)
        rules[name] = r
    db.session.flush()

    # Maintenance records (past services). The cost itself lives in the money
    # ledger as the record's linked 'entretien' expense — same as what the
    # service form does — so `record.cost` reads back through it.
    rec_specs = [
        ("BUS-02",     "oil_change", 18, 1_050_000, "Vidange + filtre",  "cash"),
        ("MAC-TSF-01", "inspection", 30, 2_400_000, "Révision 250h",     "transfer"),
        ("CIT-05",     "tires",      45, 1_800_000, "2 pneus avant",     "mobile_money"),
    ]
    for code, rtype, days_ago, cost, desc, pay in rec_specs:
        v = vehicles[code][0]
        rec = MaintenanceRecord(
            vehicle_id=v.id, type=rtype,
            date=(today - timedelta(days=days_ago)).strftime("%Y-%m-%d"),
            description=desc, supplier="Garage Central",
            kilometers_at=round(cum_km.get(code, 0), 0),
        )
        rec.set_types([rtype])
        db.session.add(rec)
        db.session.flush()
        db.session.add(Expense(
            maintenance_record_id=rec.id, vehicle_id=v.id, fleet_id=v.fleet_id,
            category="entretien", date=rec.date, amount=cost, currency="GNF",
            payment_method=pay, supplier=rec.supplier, description=desc,
        ))

    # Open alerts — the forward-looking "needs attention" list.
    alert_specs = [
        ("Vidange 5000 km", "BUS-01",     "warning",  "Vidange due (5 200 km depuis le dernier entretien)"),
        ("Révision 250 h",  "CAM-TSF-03", "critical", "Révision moteur en retard (268 h)"),
    ]
    for rule_name, code, sev, msg in alert_specs:
        v = vehicles[code][0]
        db.session.add(Alert(
            rule_id=rules[rule_name].id, vehicle_id=v.id,
            severity=sev, message=msg, status="open",
            triggered_at=datetime.utcnow() - timedelta(days=2),
        ))

    db.session.commit()

    # One demo user per system role so each onboarding flow can be tried.
    # (username, full name, password, role slug, fleet slug)
    demo_users = [
        ("manager",    "Chef Zone Nord",  "manager123",    "fleet_manager", "zone-nord"),
        ("supervisor", "Superviseur Sud", "supervisor123", "supervisor",    "zone-sud"),
        ("inspector",  "Inspecteur",      "inspector123",  "inspector",     "zone-nord"),
        ("external",   "Client externe",  "external123",   "external",      "zone-nord"),
    ]
    for username, full_name, password, role_slug, fleet_slug in demo_users:
        role = Role.query.filter_by(slug=role_slug).first()
        if not role or fleet_slug not in fleets or User.query.filter_by(username=username).first():
            continue
        u = User(username=username, full_name=full_name, is_super_admin=False, lang="fr")
        u.set_password(password)
        db.session.add(u)
        db.session.flush()
        db.session.add(UserFleet(user_id=u.id, fleet_id=fleets[fleet_slug].id, role_id=role.id))
        click.echo("  demo user: %s / %s (%s)" % (username, password, role.name))
    db.session.commit()

    click.echo(
        "Demo data seeded: %d fleets, %d vehicles, %d operators, %d daily entries, "
        "%d expenses, %d maintenance records, %d alerts."
        % (Fleet.query.count(), Vehicle.query.count(), Operator.query.count(),
           DailyEntry.query.count(), Expense.query.count(),
           MaintenanceRecord.query.count(), Alert.query.count())
    )


@app.cli.command("wipe-demo")
@click.option("--yes", is_flag=True, help="skip the confirmation prompt")
def wipe_demo_cmd(yes):
    """Permanently remove the demo data created by `seed-demo`.

    Deletes the demo fleets (Zone Nord / Zone Sud) and everything under
    them — vehicles, operators, daily entries, expenses, maintenance
    rules/records, alerts, billing rates — plus the demo 'manager' user.
    Only the demo fleets are touched; any other (real) fleet and its data
    are left intact. This is a HARD delete, not an archive.
    """
    from sqlalchemy import or_

    from models import Citerne, FuelMovement

    demo_slugs = [slug for _, slug, _ in DEMO_FLEETS]
    fleets = Fleet.query.filter(Fleet.slug.in_(demo_slugs)).all()
    fleet_ids = [f.id for f in fleets]
    vehicle_ids = [v.id for v in Vehicle.query.filter(Vehicle.fleet_id.in_(fleet_ids)).all()] if fleet_ids else []
    mgr = User.query.filter_by(username="manager", is_super_admin=False).first()

    if not fleet_ids and not mgr:
        click.echo("No demo data found — nothing to wipe.")
        return

    if not yes:
        click.echo("This permanently deletes %d demo fleet(s), %d vehicle(s) and all their "
                   "entries/expenses/records%s." %
                   (len(fleet_ids), len(vehicle_ids),
                    " + the demo 'manager' user" if mgr else ""))
        click.confirm("Proceed?", abort=True)

    d = lambda q: q.delete(synchronize_session=False)
    if vehicle_ids:
        d(DailyEntry.query.filter(DailyEntry.vehicle_id.in_(vehicle_ids)))
        d(Alert.query.filter(Alert.vehicle_id.in_(vehicle_ids)))
    if fleet_ids:
        citerne_ids = [c.id for c in Citerne.query.filter(Citerne.fleet_id.in_(fleet_ids)).all()]
        # A fuel movement hangs off a citerne or a vehicle, so it has to go
        # before both. in_([]) is a valid empty predicate, no guard needed.
        d(FuelMovement.query.filter(or_(FuelMovement.citerne_id.in_(citerne_ids),
                                        FuelMovement.vehicle_id.in_(vehicle_ids))))
        # Expenses / rules / records / rates are keyed by fleet (or its vehicles).
        d(Expense.query.filter(Expense.fleet_id.in_(fleet_ids)))
        if vehicle_ids:
            d(MaintenanceRecord.query.filter(MaintenanceRecord.vehicle_id.in_(vehicle_ids)))
        d(MaintenanceRule.query.filter(MaintenanceRule.fleet_id.in_(fleet_ids)))
        d(FleetRate.query.filter(FleetRate.fleet_id.in_(fleet_ids)))
        d(Citerne.query.filter(Citerne.fleet_id.in_(fleet_ids)))
        d(Vehicle.query.filter(Vehicle.fleet_id.in_(fleet_ids)))      # before operators (FK)
        d(Operator.query.filter(Operator.fleet_id.in_(fleet_ids)))
        d(UserFleet.query.filter(UserFleet.fleet_id.in_(fleet_ids)))
        # The approval queue and the audit trail carry a fleet_id of their own;
        # left behind, either one blocks the fleet delete on a FK violation.
        d(PendingChange.query.filter(PendingChange.fleet_id.in_(fleet_ids)))
        d(AuditLog.query.filter(AuditLog.fleet_id.in_(fleet_ids)))
        d(Fleet.query.filter(Fleet.id.in_(fleet_ids)))
    if mgr:
        d(UserFleet.query.filter_by(user_id=mgr.id))
        db.session.delete(mgr)
    db.session.commit()
    click.echo("Demo data wiped.")


@app.cli.command("wipe-all")
@click.option("--keep-fleet", "keep_slug", default=None, metavar="SLUG",
              help="spare this fleet and everything attached to it")
@click.option("--users", "users_mode", default="fleet", show_default=True,
              type=click.Choice(["fleet", "admins"]),
              help="'fleet' also keeps users assigned to the spared fleet; "
                   "'admins' keeps super admins only")
@click.option("--yes", is_flag=True, help="skip the confirmation prompt")
def wipe_all_cmd(keep_slug, users_mode, yes):
    """Permanently remove operational data, optionally sparing one fleet.

    With no options this empties every operational table — fleets, vehicles,
    operators, citernes, entries, fuel movements, expenses, maintenance
    rules/records, alerts, billing rates, the approval queue and the audit log
    — and deletes every non-super-admin user.

    With `--keep-fleet SLUG` that fleet survives along with everything hanging
    off it, and only the rest goes. Rows belonging to no fleet at all (a
    company-wide expense, a stale approval, a login audit line) count as "the
    rest" and are removed either way — that blind spot is what made `wipe-demo`
    fail. The exception is a maintenance rule targeting a category or all
    vehicles: it has no fleet but still governs the fleet you are keeping, so
    it stays.

    Always kept, so the app still boots: permissions, roles and their mappings,
    vehicle categories, app settings, and every super admin. Photos in S3 are
    NOT deleted — only the rows pointing at them.

    This is a HARD delete with no archive and no undo. Back the database up
    first.
    """
    from sqlalchemy import and_, or_

    from models import Citerne, FuelMovement

    keep_fleet = None
    if keep_slug:
        keep_fleet = Fleet.query.filter_by(slug=keep_slug).first()
        if not keep_fleet:
            known = ", ".join(f.slug for f in Fleet.query.order_by(Fleet.slug).all()) or "(none)"
            click.echo("No fleet with slug %r. Existing slugs: %s" % (keep_slug, known), err=True)
            raise SystemExit(1)

    admins = User.query.filter_by(is_super_admin=True).all()
    if not admins:
        click.echo("No super admin found — refusing to wipe, you would be locked out. "
                   "Run `flask seed-super-admin` first.", err=True)
        raise SystemExit(1)

    # Everything being spared, resolved to id lists up front. All empty when no
    # fleet is kept, which is what turns this into a full wipe.
    fleet_ids = [keep_fleet.id] if keep_fleet else []
    veh_ids = [v.id for v in Vehicle.query.filter(Vehicle.fleet_id.in_(fleet_ids)).all()]
    op_ids  = [o.id for o in Operator.query.filter(Operator.fleet_id.in_(fleet_ids)).all()]
    cit_ids = [c.id for c in Citerne.query.filter(Citerne.fleet_id.in_(fleet_ids)).all()]

    user_ids = {u.id for u in admins}
    if keep_fleet and users_mode == "fleet":
        user_ids |= {uf.user_id for uf in UserFleet.query.filter_by(fleet_id=keep_fleet.id).all()}
    user_ids = sorted(user_ids)

    rule_ids = []
    if keep_fleet:
        rule_ids = [r.id for r in MaintenanceRule.query.filter(or_(
            MaintenanceRule.fleet_id.in_(fleet_ids),
            MaintenanceRule.vehicle_id.in_(veh_ids),
            # Neither field set = targets a category or every vehicle, so the
            # rule is global and still governs the fleet being kept.
            and_(MaintenanceRule.fleet_id.is_(None),
                 MaintenanceRule.vehicle_id.is_(None)))).all()]

    # notin_([]) is not valid SQL, hence the sentinel no id can match.
    def stray(col, ids):
        """Row whose link is missing or points at something being deleted."""
        return or_(col.is_(None), col.notin_(ids or [0]))

    def points_out(col, ids):
        """Row whose link is set and points at something being deleted. A null
        passes, for columns where null is meaningful — a direct fill has no
        citerne, an unreviewed request has no reviewer."""
        return and_(col.isnot(None), col.notin_(ids or [0]))

    def others(model, ids):
        return model.query.filter(model.id.notin_(ids)) if ids else model.query

    # Ordered so a row is always deleted before whatever it points at. Alerts
    # and expenses lead, because both cite a maintenance record (the one that
    # resolved the alert, the one that billed the expense); vehicles precede
    # operators, a vehicle citing its default driver; and everything
    # fleet-scoped precedes the fleets themselves.
    doomed = [
        ("alerts", Alert.query.filter(or_(stray(Alert.vehicle_id, veh_ids),
                                          stray(Alert.rule_id, rule_ids)))),
        # A split cost's shares go before the costs and the machines they cite.
        ("expense shares", ExpenseShare.query.filter(or_(
            points_out(ExpenseShare.vehicle_id, veh_ids),
            ExpenseShare.expense_id.in_(db.session.query(Expense.id).filter(or_(
                stray(Expense.fleet_id, fleet_ids), points_out(Expense.vehicle_id, veh_ids))))))),
        ("expenses", Expense.query.filter(or_(stray(Expense.fleet_id, fleet_ids),
                                              points_out(Expense.vehicle_id, veh_ids)))),
        ("daily entries", DailyEntry.query.filter(stray(DailyEntry.vehicle_id, veh_ids))),
        ("fuel movements", FuelMovement.query.filter(or_(
            points_out(FuelMovement.citerne_id, cit_ids),
            points_out(FuelMovement.vehicle_id, veh_ids),
            and_(FuelMovement.citerne_id.is_(None), FuelMovement.vehicle_id.is_(None))))),
        ("maintenance records", MaintenanceRecord.query.filter(or_(
            stray(MaintenanceRecord.vehicle_id, veh_ids),
            points_out(MaintenanceRecord.rule_id, rule_ids)))),
        ("maintenance rules", others(MaintenanceRule, rule_ids)),
        ("citernes", others(Citerne, cit_ids)),
        ("vehicles", others(Vehicle, veh_ids)),
        ("operators", others(Operator, op_ids)),
        ("billing rates", FleetRate.query.filter(stray(FleetRate.fleet_id, fleet_ids))),
        ("pending changes", PendingChange.query.filter(or_(
            stray(PendingChange.fleet_id, fleet_ids),
            points_out(PendingChange.requested_by, user_ids),
            points_out(PendingChange.reviewed_by, user_ids)))),
        # Scoped by fleet alone: an audit line snapshots its actor's username,
        # so losing the user is no reason to lose the trail — user_id is
        # nullable and gets blanked below.
        ("audit log entries", AuditLog.query.filter(stray(AuditLog.fleet_id, fleet_ids))),
        ("user-fleet links", UserFleet.query.filter(or_(
            stray(UserFleet.fleet_id, fleet_ids),
            stray(UserFleet.user_id, user_ids)))),
        ("fleets", others(Fleet, fleet_ids)),
        ("users", User.query.filter(User.id.notin_(user_ids))),
    ]

    counts = [(label, q.count()) for label, q in doomed]
    if not any(n for _, n in counts):
        click.echo("Nothing to wipe — the database already looks like this.")
        return

    if not yes:
        click.echo("This permanently deletes:")
        for label, n in counts:
            if n:
                click.echo("  %6d %s" % (n, label))
        if keep_fleet:
            click.echo("Keeping fleet %r (%s): %d vehicle(s), %d operator(s), %d citerne(s)."
                       % (keep_fleet.name, keep_fleet.slug,
                          len(veh_ids), len(op_ids), len(cit_ids)))
        else:
            click.echo("Keeping no fleet at all — this is a full wipe.")
        kept_names = [u.username for u in User.query.filter(User.id.in_(user_ids)).all()]
        click.echo("Keeping %d user(s): %s" % (len(kept_names), ", ".join(kept_names)))
        click.confirm("Proceed?", abort=True)

    for label, q in doomed:
        if label == "users":
            # A row we are keeping may still credit a user about to be deleted
            # — created_by, recorded_by, resolved_by, updated_by. Every such
            # column is nullable, so blank the stale ones instead of letting
            # the delete cascade into data we meant to spare. Walked off the
            # mappers so a column added later is covered without editing this.
            for mapper in db.Model.registry.mappers:
                for col in mapper.columns:
                    if not col.nullable:
                        continue
                    if not any(fk.column.table.name == "users" for fk in col.foreign_keys):
                        continue
                    (mapper.class_.query
                     .filter(col.isnot(None), col.notin_(user_ids or [0]))
                     .update({col: None}, synchronize_session=False))
        q.delete(synchronize_session=False)
    db.session.commit()

    click.echo("Wiped. Kept %s and %d user(s); permissions, roles, categories "
               "and settings left intact."
               % (("fleet %r" % keep_fleet.slug) if keep_fleet else "no fleet",
                  len(user_ids)))


# ── Blueprints ───────────────────────────────────────────────────────────────
# Imported here, after the helpers and `app` are defined, so blueprint modules
# can `from app import ...` without tripping a circular import. Each feature
# module (admin, vehicles, entries, …) registers as its own blueprint.
from blueprints.admin import admin_bp  # noqa: E402
from blueprints.entries import entries_bp  # noqa: E402
from blueprints.expenses import expenses_bp  # noqa: E402
from blueprints.carburant import carburant_bp  # noqa: E402
from blueprints.maintenance import maintenance_bp  # noqa: E402
from blueprints.operators import operators_bp  # noqa: E402
from blueprints.vehicles import vehicles_bp  # noqa: E402
from blueprints.approvals import approvals_bp  # noqa: E402  (imports entries/maintenance)
from blueprints.insights import insights_bp  # noqa: E402
from blueprints.invoicing import invoicing_bp  # noqa: E402
from blueprints.stock import stock_bp  # noqa: E402
from blueprints.stores import stores_bp  # noqa: E402
from blueprints.supplier_invoices import supplier_invoices_bp  # noqa: E402
from blueprints.staff import staff_bp  # noqa: E402
from blueprints.accounts import accounts_bp  # noqa: E402  (imports expenses)
from blueprints.finance import finance_bp  # noqa: E402
from blueprints.purchases import purchases_bp  # noqa: E402  (imports supplier_invoices)
from blueprints.notifications import notifications_bp  # noqa: E402
from blueprints.supplier_reports import supplier_reports_bp  # noqa: E402
from blueprints.client_reports import client_reports_bp  # noqa: E402
from blueprints.payroll import payroll_bp  # noqa: E402
from blueprints.supplier_import import supplier_import_bp  # noqa: E402

app.register_blueprint(admin_bp)
app.register_blueprint(vehicles_bp)
app.register_blueprint(operators_bp)
app.register_blueprint(entries_bp)
app.register_blueprint(expenses_bp)
app.register_blueprint(carburant_bp)
app.register_blueprint(maintenance_bp)
app.register_blueprint(approvals_bp)
app.register_blueprint(insights_bp)
app.register_blueprint(invoicing_bp)
app.register_blueprint(stock_bp)
app.register_blueprint(stores_bp)
app.register_blueprint(supplier_invoices_bp)
app.register_blueprint(staff_bp)
app.register_blueprint(accounts_bp)
app.register_blueprint(finance_bp)
app.register_blueprint(purchases_bp)
app.register_blueprint(notifications_bp)
app.register_blueprint(supplier_reports_bp)
app.register_blueprint(client_reports_bp)
app.register_blueprint(payroll_bp)
app.register_blueprint(supplier_import_bp)


# ── Boot ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=True)
