"""Admin blueprint — the configuration pages.

Two tiers of access live here:

  * Fleets, roles and vehicle categories are *delegatable*: they are guarded by
    the `admin.fleets` / `admin.roles` / `admin.categories` permissions, so the
    super admin can hand them to a role (a Manager, typically) instead of doing
    every setup change themselves. See ASSIGNABLE_ADMIN_PERMS below.
  * Users, settings and the audit log stay super-admin-only — they are the keys
    to the house, not day-to-day setup.

Helpers (require_perm, super_admin_required, log_action, slugify, get_t) are
imported from app.py; this module is imported at the bottom of app.py once
those exist, so there is no circular-import problem.
"""
from datetime import date, datetime, timedelta

from flask import (Blueprint, abort, flash, redirect, render_template,
                   request, url_for)
from flask_login import current_user, login_required

from app import (HIDDEN_PERMS, get_t, has_perm, is_modal_request, log_action,
                 modal_ok, require_perm, slugify, super_admin_required,
                 tombstone_system_role)
from vehicle_images import available_default_images, is_default_image
from models import (Alert, AppSetting, AuditLog, Citerne, DailyEntry, Expense,
                    Fleet, FleetRate, FuelMovement, MaintenanceRecord,
                    MaintenanceRule, Operator, PendingChange, Permission, Role,
                    RolePermission, Staff, User, UserFleet, Vehicle, VehicleCategory, db)

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

# The Administration permissions the super admin may hand to a role. Everything
# else in that category (admin.users, admin.settings) stays super-admin-only and
# is never rendered in the role grid.
ASSIGNABLE_ADMIN_PERMS = ("admin.fleets", "admin.roles", "admin.categories")

OWN_ROLE_MSG = ("Vous ne pouvez pas modifier votre propre rôle. "
                "Demandez au super administrateur.")


def _valid_iso_date(s):
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except (TypeError, ValueError):
        return False


# ── Fleets ────────────────────────────────────────────────────────────────────


def _fleet_usage(fleet):
    """What is still attached to a fleet, and whether it can be deleted.

    "vehicles" counts live machines only. A machine that logged something and
    was then deleted keeps a tombstone row, which still carries fleet_id — so
    counting those would report phantom vehicles for a fleet that visibly has
    none, and block a delete no one could explain.

    Everything listed in `blockers` holds real data and stops a delete. Empty
    tombstones and billing rates do not: they are removed with the fleet, the
    first having no history behind it and the second being priced per fleet.
    """
    vids = [v.id for v in Vehicle.query.filter_by(fleet_id=fleet.id).all()]
    live = Vehicle.query.filter_by(fleet_id=fleet.id).filter(
        Vehicle.deleted_at.is_(None)).count()
    usage = {
        "vehicles":  live,
        "users":     UserFleet.query.filter_by(fleet_id=fleet.id).count(),
        "operators": Operator.query.filter_by(fleet_id=fleet.id).count(),
        "citernes":  Citerne.query.filter_by(fleet_id=fleet.id).count(),
        # A rule can target the fleet or one of its machines directly; the
        # second kind carries no fleet_id, and missing it would let the delete
        # remove a vehicle the rule still points at.
        "rules":     MaintenanceRule.query.filter(db.or_(
            MaintenanceRule.fleet_id == fleet.id,
            MaintenanceRule.vehicle_id.in_(vids) if vids else db.false())).count(),
        "expenses":  Expense.query.filter_by(fleet_id=fleet.id).count(),
        "pending":   PendingChange.query.filter_by(fleet_id=fleet.id).count(),
        "entries":   DailyEntry.query.filter(DailyEntry.vehicle_id.in_(vids)).count() if vids else 0,
        "movements": FuelMovement.query.filter(FuelMovement.vehicle_id.in_(vids)).count() if vids else 0,
        "records":   MaintenanceRecord.query.filter(
            MaintenanceRecord.vehicle_id.in_(vids)).count() if vids else 0,
        "tombstones": len(vids) - live,
        # An archived driver still pins the fleet but is hidden behind the
        # "show archived" toggle, so the list looks empty while the delete
        # stays blocked. Recorded here so the page can point at the right view.
        "operators_active": Operator.query.filter_by(fleet_id=fleet.id,
                                                     is_active=True).count(),
    }
    usage["blockers"] = [k for k in ("vehicles", "users", "operators", "citernes",
                                     "rules", "expenses", "pending", "entries",
                                     "movements", "records") if usage[k]]
    usage["deletable"] = not usage["blockers"]
    return usage


@admin_bp.route("/fleets")
@login_required
@require_perm("admin.fleets")
def fleets():
    show_archived = request.args.get("archived") == "1"
    rows = (Fleet.query.filter(Fleet.is_active.is_(not show_archived))
            .order_by(Fleet.name).all())
    counts = {f.id: _fleet_usage(f) for f in rows}
    cat_labels = {c.code: c for c in VehicleCategory.query.all()}
    archived_count = Fleet.query.filter(Fleet.is_active.is_(False)).count()
    return render_template(
        "admin_fleets.html", fleets=rows, counts=counts, cat_labels=cat_labels,
        show_archived=show_archived, archived_count=archived_count,
    )


def _render_fleet_form(fleet, error=None):
    """Render the fleet form as a modal partial or a full page."""
    categories = VehicleCategory.query.order_by(VehicleCategory.sort_order).all()
    if request.method == "POST":
        selected = request.form.getlist("categories")
    else:
        selected = list(fleet.categories or []) if fleet else []
    # Current billing rate per category (in force today) to prefill the inputs.
    tpl = "_fleet_form.html" if is_modal_request() else "admin_fleet_form.html"
    status = 422 if (error and is_modal_request()) else 200
    return render_template(tpl, fleet=fleet, categories=categories,
                           selected_codes=selected,
                           today=date.today().isoformat(), error=error), status


@admin_bp.route("/fleets/new", methods=["GET", "POST"])
@login_required
@require_perm("admin.fleets")
def fleet_new():
    if request.method == "POST":
        error = _save_fleet(None)
        if error:
            return _render_fleet_form(None, error)
        flash("success|" + get_t().get("fleet.created", "Flotte créée."))
        return modal_ok() if is_modal_request() else redirect(url_for("admin.fleets"))
    return _render_fleet_form(None)


@admin_bp.route("/fleets/<int:fleet_id>/edit", methods=["GET", "POST"])
@login_required
@require_perm("admin.fleets")
def fleet_edit(fleet_id):
    fleet = db.session.get(Fleet, fleet_id)
    if not fleet:
        abort(404)
    if request.method == "POST":
        error = _save_fleet(fleet)
        if error:
            return _render_fleet_form(fleet, error)
        flash("success|" + get_t().get("fleet.updated", "Flotte mise à jour."))
        return modal_ok() if is_modal_request() else redirect(url_for("admin.fleets"))
    return _render_fleet_form(fleet)


@admin_bp.route("/fleets/<int:fleet_id>/delete", methods=["POST"])
@login_required
@require_perm("admin.fleets")
def fleet_delete(fleet_id):
    """Soft delete: archive the fleet (preserves its vehicles/history)."""
    fleet = db.session.get(Fleet, fleet_id)
    if not fleet:
        abort(404)
    t = get_t()
    fleet.is_active = False
    log_action("ARCHIVE", "fleet", resource_id=fleet_id,
               detail=f"Archived fleet '{fleet.name}'")
    db.session.commit()
    flash("success|" + t.get("fleet.archived", "Flotte archivée."))
    return redirect(url_for("admin.fleets"))


@admin_bp.route("/fleets/<int:fleet_id>/destroy", methods=["POST"])
@login_required
@require_perm("admin.fleets")
def fleet_destroy(fleet_id):
    """Hard delete, allowed only while nothing of substance hangs off the fleet.

    Re-checked here rather than trusting the button, since the list may have
    been rendered before someone else added a vehicle.
    """
    fleet = db.session.get(Fleet, fleet_id)
    if not fleet:
        abort(404)
    t = get_t()
    back = url_for("admin.fleets", archived=1) if request.form.get("archived") \
        else url_for("admin.fleets")

    usage = _fleet_usage(fleet)
    if not usage["deletable"]:
        flash("error|" + t.get("fleet.err.delete_blocked",
                               "Impossible de supprimer : des éléments sont encore "
                               "rattachés à cette flotte."))
        return redirect(back)

    name, dead = fleet.name, usage["tombstones"]
    # Empty tombstones only — a machine with history would have shown up as a
    # blocker above, so nothing here can orphan anything. Their alerts go too:
    # an alert is derived from a rule and regenerates, it never blocks, but it
    # does hold a non-null vehicle_id that would refuse the delete.
    vids = [v.id for v in Vehicle.query.filter_by(fleet_id=fleet_id).all()]
    if vids:
        Alert.query.filter(Alert.vehicle_id.in_(vids)).delete(synchronize_session=False)
    Vehicle.query.filter_by(fleet_id=fleet_id).delete(synchronize_session=False)
    rates = FleetRate.query.filter_by(fleet_id=fleet_id).delete(synchronize_session=False)
    # The audit trail outlives the fleet: unhook the lines instead of dropping them.
    AuditLog.query.filter_by(fleet_id=fleet_id).update({AuditLog.fleet_id: None},
                                                       synchronize_session=False)
    db.session.delete(fleet)
    log_action("DELETE", "fleet", resource_id=fleet_id,
               detail="Deleted fleet '%s'%s%s"
                      % (name,
                         " + %d empty vehicle row(s)" % dead if dead else "",
                         " + %d stale rate(s)" % rates if rates else ""))
    db.session.commit()
    flash("success|" + t.get("fleet.deleted", "Flotte supprimée."))
    return redirect(back)


@admin_bp.route("/fleets/<int:fleet_id>/reactivate", methods=["POST"])
@login_required
@require_perm("admin.fleets")
def fleet_reactivate(fleet_id):
    fleet = db.session.get(Fleet, fleet_id)
    if not fleet:
        abort(404)
    fleet.is_active = True
    log_action("REACTIVATE", "fleet", resource_id=fleet_id,
               detail=f"Reactivated fleet '{fleet.name}'")
    db.session.commit()
    flash("success|" + get_t().get("fleet.reactivated", "Flotte réactivée."))
    return redirect(url_for("admin.fleets"))


def _fleet_admin_role_for(user):
    """The role this user already holds that lets them manage fleets — reused
    to give a fleet's creator the same control on the fleet they just made.
    Prefers a role carrying admin.fleets; falls back to any role they hold."""
    fallback = None
    for uf in user.user_fleets:
        if not uf.role:
            continue
        fallback = fallback or uf.role
        if any(rp.permission.key == "admin.fleets" for rp in uf.role.role_permissions):
            return uf.role
    return fallback


def _save_fleet(fleet):
    """Create (fleet=None) or update a fleet from request.form.

    Returns a localized error message on validation failure, or None on
    success (in which case the change is committed and audit-logged).
    """
    t = get_t()
    name = (request.form.get("name") or "").strip()
    slug_in = (request.form.get("slug") or "").strip()
    description = (request.form.get("description") or "").strip()
    selected = request.form.getlist("categories")

    if not name:
        return t.get("fleet.err.name_required", "Le nom est obligatoire.")

    slug = slugify(slug_in or name)

    # Uniqueness — case-insensitive on name, exact on slug, excluding self.
    name_clash = Fleet.query.filter(db.func.lower(Fleet.name) == name.lower())
    slug_clash = Fleet.query.filter(Fleet.slug == slug)
    if fleet:
        name_clash = name_clash.filter(Fleet.id != fleet.id)
        slug_clash = slug_clash.filter(Fleet.id != fleet.id)
    if name_clash.first():
        return t.get("fleet.err.name_taken", "Une flotte porte déjà ce nom.")
    if slug_clash.first():
        return t.get("fleet.err.slug_taken",
                     "Cet identifiant (slug) est déjà utilisé.")

    # Keep only codes that map to a real category.
    valid_codes = {c.code for c in VehicleCategory.query.all()}
    categories = [c for c in selected if c in valid_codes]

    creating = fleet is None
    if creating:
        fleet = Fleet(name=name, slug=slug,
                      description=description or None, categories=categories)
        db.session.add(fleet)
    else:
        fleet.name = name
        fleet.slug = slug
        fleet.description = description or None
        fleet.categories = categories
    db.session.flush()  # assign id for the audit log on create

    # A delegated (non-super) admin who creates a fleet gets access to it right
    # away — otherwise the fleet they just made would be scoped out of their own
    # selectors (invisible). Super admins already see every fleet, so skip them.
    if creating and not current_user.is_super_admin:
        role = _fleet_admin_role_for(current_user)
        if role:
            db.session.add(UserFleet(user_id=current_user.id, fleet_id=fleet.id,
                                     role_id=role.id, assigned_by=current_user.id))

    # Prices are no longer set here: a machine's rate belongs to its client
    # (Facturation > Clients), dated there.

    log_action(
        "CREATE" if creating else "UPDATE", "fleet",
        resource_id=fleet.id, fleet_id=fleet.id,
        detail=f"{'Created' if creating else 'Updated'} fleet "
               f"'{name}' ({len(categories)} categories)",
    )
    db.session.commit()
    return None


# ── Roles ─────────────────────────────────────────────────────────────────────

# Permission grid layout: resources (rows grouped) × actions.
RES_ORDER = ["dashboard", "vehicle", "operator", "entry", "maintenance_record",
             "maintenance_rule", "alert", "expense", "carburant", "stock",
             "purchase_order", "insights", "invoicing", "report", "admin"]
ACTION_ORDER = ["view", "create", "edit", "delete", "manage", "export", "resolve",
                "dismiss", "fleets", "roles", "categories"]


def _editable_perms():
    """The permissions the *current* user is allowed to grant to a role.

    Three filters, in order:
      1. modules hidden app-wide (app.HIDDEN_PERMS) are never grantable;
      2. of the Administration category only ASSIGNABLE_ADMIN_PERMS shows up —
         user management and settings are not delegatable;
      3. you can only delegate downwards: a non-super-admin sees exactly the
         permissions they hold themselves, so nobody can grant more power than
         they have. Grants outside this list are carried over untouched on save.
    """
    perms = [p for p in Permission.query.all()
             if p.key not in HIDDEN_PERMS
             and (p.category != "Administration" or p.key in ASSIGNABLE_ADMIN_PERMS)]
    if not current_user.is_super_admin:
        perms = [p for p in perms if has_perm(p.key)]
    return perms


def _can_delegate_approval():
    """Only someone who can approve may hand approval authority to a role."""
    return (current_user.is_super_admin
            or any(uf.role and uf.role.can_approve for uf in current_user.user_fleets))


def _owns_role(role):
    """True if the current user is assigned this role — you cannot edit the
    role you sit on (that is how you lock yourself out, or quietly promote
    yourself). The super admin is exempt: they hold no role."""
    if not role or current_user.is_super_admin:
        return False
    return any(uf.role_id == role.id for uf in current_user.user_fleets)


def _permission_groups():
    """[(resource, [permissions ordered by action])] over _editable_perms().

    RES_ORDER only decides the running order. A resource missing from it still
    shows, at the end — a new module must never go ungrantable just because
    nobody remembered to add it to a list up here.
    """
    perms = _editable_perms()
    by_res = {}
    for p in perms:
        by_res.setdefault(p.resource, []).append(p)
    ordered = RES_ORDER + sorted(r for r in by_res if r not in RES_ORDER)
    groups = []
    for res in ordered:
        if res in by_res:
            rows = sorted(by_res[res], key=lambda p: ACTION_ORDER.index(p.action)
                          if p.action in ACTION_ORDER else 99)
            groups.append((res, rows))
    return groups


def _role_state_map(role):
    """permission_id -> 'direct' | 'approval' for a role's current grants."""
    if not role:
        return {}
    return {rp.permission_id: ("approval" if rp.requires_approval else "direct")
            for rp in role.role_permissions}


def _submitted_state():
    state = {}
    for p in Permission.query.all():
        v = request.form.get("perm_%d" % p.id)
        if v in ("direct", "approval"):
            state[p.id] = v
    return state


@admin_bp.route("/roles")
@login_required
@require_perm("admin.roles")
def roles():
    show_archived = request.args.get("archived") == "1"
    rows = (Role.query.filter(Role.is_active.is_(not show_archived))
            .order_by(Role.is_system.desc(), Role.name).all())
    counts = {r.id: len(r.role_permissions) for r in rows}
    # How many people hold each role — decides whether it can be deleted at all.
    held = {r.id: UserFleet.query.filter_by(role_id=r.id).count() for r in rows}
    archived_count = Role.query.filter(Role.is_active.is_(False)).count()
    own_ids = {uf.role_id for uf in current_user.user_fleets} if not current_user.is_super_admin else set()
    return render_template("admin_roles.html", roles=rows, counts=counts, held=held,
                           show_archived=show_archived, archived_count=archived_count,
                           own_role_ids=own_ids)


@admin_bp.route("/roles/new", methods=["GET", "POST"])
@login_required
@require_perm("admin.roles")
def role_new():
    if request.method == "POST":
        error = _save_role(None)
        if error:
            flash("error|" + error)
        else:
            flash("success|" + get_t().get("role.created", "Rôle créé."))
            return redirect(url_for("admin.roles"))
    state = _submitted_state() if request.method == "POST" else {}
    return render_template("admin_role_form.html", role=None,
                           groups=_permission_groups(), state=state,
                           can_delegate_approval=_can_delegate_approval())


@admin_bp.route("/roles/<int:role_id>/edit", methods=["GET", "POST"])
@login_required
@require_perm("admin.roles")
def role_edit(role_id):
    role = db.session.get(Role, role_id)
    if not role:
        abort(404)
    if _owns_role(role):
        flash("error|" + get_t().get("role.err.own_role", OWN_ROLE_MSG))
        return redirect(url_for("admin.roles"))
    if request.method == "POST":
        error = _save_role(role)
        if error:
            flash("error|" + error)
        else:
            flash("success|" + get_t().get("role.updated", "Rôle mis à jour."))
            return redirect(url_for("admin.roles"))
    state = _submitted_state() if request.method == "POST" else _role_state_map(role)
    return render_template("admin_role_form.html", role=role,
                           groups=_permission_groups(), state=state,
                           can_delegate_approval=_can_delegate_approval())


@admin_bp.route("/roles/<int:role_id>/delete", methods=["POST"])
@login_required
@require_perm("admin.roles")
def role_delete(role_id):
    """Soft delete: archive the role (assignments are kept; reversible)."""
    role = db.session.get(Role, role_id)
    if not role:
        abort(404)
    t = get_t()
    if _owns_role(role):
        flash("error|" + t.get("role.err.own_role", OWN_ROLE_MSG))
        return redirect(url_for("admin.roles"))
    role.is_active = False
    log_action("ARCHIVE", "role", resource_id=role_id,
               detail=f"Archived role '{role.name}'")
    db.session.commit()
    flash("success|" + t.get("role.archived", "Rôle archivé."))
    return redirect(url_for("admin.roles"))


@admin_bp.route("/roles/<int:role_id>/reactivate", methods=["POST"])
@login_required
@require_perm("admin.roles")
def role_reactivate(role_id):
    role = db.session.get(Role, role_id)
    if not role:
        abort(404)
    role.is_active = True
    log_action("REACTIVATE", "role", resource_id=role_id,
               detail=f"Reactivated role '{role.name}'")
    db.session.commit()
    flash("success|" + get_t().get("role.reactivated", "Rôle réactivé."))
    return redirect(url_for("admin.roles"))


@admin_bp.route("/roles/<int:role_id>/destroy", methods=["POST"])
@login_required
@require_perm("admin.roles")
def role_destroy(role_id):
    """Delete a role for good, unlike archiving.

    Only safe while nobody holds it: user_fleets.role_id is NOT NULL, so
    deleting an assigned role would strand its users without access. The
    role's permission rows go with it (cascade on the relationship).
    """
    role = db.session.get(Role, role_id)
    if not role:
        abort(404)
    t = get_t()
    if _owns_role(role):
        flash("error|" + t.get("role.err.own_role", OWN_ROLE_MSG))
        return redirect(url_for("admin.roles"))
    held = UserFleet.query.filter_by(role_id=role.id).count()
    if held:
        flash("error|" + t.get("role.err.in_use", "Ce rôle est attribué à des utilisateurs.")
              + " (%d)" % held)
        return redirect(url_for("admin.roles"))
    name = role.name
    log_action("DELETE", "role", resource_id=role_id, detail=f"Deleted role '{name}'")
    # `flask seed` runs on every boot and would re-create a system role, so
    # record that this deletion was deliberate.
    if role.is_system:
        tombstone_system_role(role.slug)
    db.session.delete(role)
    db.session.commit()
    flash("success|" + t.get("role.deleted", "Rôle supprimé.") + " — " + name)
    return redirect(url_for("admin.roles"))


def _save_role(role):
    t = get_t()
    if _owns_role(role):
        return t.get("role.err.own_role", OWN_ROLE_MSG)
    name = (request.form.get("name") or "").strip()
    description = (request.form.get("description") or "").strip()
    can_approve = request.form.get("can_approve") is not None
    approves_logistics = request.form.get("approves_logistics") is not None
    approves_finance = request.form.get("approves_finance") is not None
    approves_manager = request.form.get("approves_manager") is not None
    approves_payroll = request.form.get("approves_payroll") is not None
    if not name:
        return t.get("role.err.name_required", "Le nom est obligatoire.")
    clash = Role.query.filter(db.func.lower(Role.name) == name.lower())
    if role:
        clash = clash.filter(Role.id != role.id)
    if clash.first():
        return t.get("role.err.name_taken", "Un rôle porte déjà ce nom.")

    if not _can_delegate_approval():
        can_approve = role.can_approve if role else False
        approves_logistics = role.approves_logistics if role else False
        approves_finance = role.approves_finance if role else False
        approves_manager = role.approves_manager if role else False
        approves_payroll = role.approves_payroll if role else False

    creating = role is None
    if creating:
        role = Role(name=name, slug=slugify(name), description=description or None,
                    can_approve=can_approve, approves_logistics=approves_logistics,
                    approves_finance=approves_finance, approves_manager=approves_manager,
                    approves_payroll=approves_payroll,
                    is_system=False, created_by=current_user.id)
        db.session.add(role)
        db.session.flush()
    else:
        role.name = name
        role.description = description or None
        role.can_approve = can_approve
        role.approves_logistics = approves_logistics
        role.approves_finance = approves_finance
        role.approves_manager = approves_manager
        role.approves_payroll = approves_payroll

    # Rebuild the role's permissions from the tri-state grid. Anything outside
    # the editor's reach (hidden modules, non-delegatable admin perms, powers
    # the editor doesn't hold) has no radio on the form, so carry it over
    # instead of silently dropping it.
    editable = _editable_perms()
    editable_ids = {p.id for p in editable}
    kept = [(rp.permission_id, rp.requires_approval)
            for rp in role.role_permissions
            if rp.permission_id not in editable_ids]
    RolePermission.query.filter_by(role_id=role.id).delete()
    for pid, approval in kept:
        db.session.add(RolePermission(role_id=role.id, permission_id=pid,
                                      requires_approval=approval))
    for p in editable:
        v = request.form.get("perm_%d" % p.id)
        # Admin permissions gate a config screen outright — there is no
        # "submit for approval" path behind them, so they are grant-or-not.
        if v == "direct" or (v == "approval" and p.category == "Administration"):
            db.session.add(RolePermission(role_id=role.id, permission_id=p.id, requires_approval=False))
        elif v == "approval":
            db.session.add(RolePermission(role_id=role.id, permission_id=p.id, requires_approval=True))
    log_action("CREATE" if creating else "UPDATE", "role", resource_id=role.id,
               detail="%s role '%s'" % ("Created" if creating else "Updated", name))
    db.session.commit()
    return None


# ── Users ──────────────────────────────────────────────────────────────────────


@admin_bp.route("/users")
@login_required
@super_admin_required
def users():
    show_archived = request.args.get("archived") == "1"
    rows = (User.query.filter_by(is_super_admin=False)
            .filter(User.is_active.is_(not show_archived))
            .order_by(User.username).all())
    fleets_by_id = {f.id: f for f in Fleet.query.all()}
    roles_by_id = {r.id: r for r in Role.query.all()}
    assigns = {
        u.id: [(fleets_by_id.get(uf.fleet_id), roles_by_id.get(uf.role_id))
               for uf in UserFleet.query.filter_by(user_id=u.id).all()]
        for u in rows
    }
    archived_count = User.query.filter_by(is_super_admin=False).filter(User.is_active.is_(False)).count()
    # The super admins are listed too, first: whoever holds full access must
    # be visible. Only the principal (the first one made) manages the others.
    supers = (User.query.filter_by(is_super_admin=True)
              .filter(User.is_active.is_(not show_archived))
              .order_by(User.id).all())
    return render_template("admin_users.html", users=rows, supers=supers, assigns=assigns,
                           principal_id=(principal_super_admin().id if supers else None),
                           i_am_principal=is_principal(),
                           show_archived=show_archived, archived_count=archived_count)


def _free_people(user=None):
    """Employees a login can be tied to: active, without a login yet -- plus
    the one this login already belongs to."""
    q = Staff.query.filter(Staff.kind == "employee", Staff.is_active.is_(True))
    taken = db.session.query(User.staff_id).filter(User.staff_id.isnot(None))
    if user is not None and user.staff_id:
        taken = taken.filter(User.id != user.id)
    return q.filter(Staff.id.notin_(taken)).order_by(Staff.last_name, Staff.first_name).all()


def _read_person_link(user=None):
    """The employee picked on the login form, or None for somebody from
    outside. Returns (person, error)."""
    sid = request.form.get("staff_id", type=int)
    if not sid:
        return None, None
    person = db.session.get(Staff, sid)
    if person is None or person.id not in {p.id for p in _free_people(user)}:
        return None, get_t()["user.err.person"]
    return person, None


def _create_user():
    t = get_t()
    username = (request.form.get("username") or "").strip().lower()
    full_name = (request.form.get("full_name") or "").strip()
    email = (request.form.get("email") or "").strip().lower() or None
    phone = (request.form.get("phone") or "").strip() or None
    password = request.form.get("password") or ""
    is_active = request.form.get("is_active") is not None
    person, perr = _read_person_link()
    if perr:
        return perr, None
    if person is not None:
        # An employee's login carries the name and phone of his file.
        full_name, phone = person.name[:120], person.phone
    if not username:
        return t.get("user.err.username_required", "Nom d'utilisateur obligatoire."), None
    if not full_name:
        return t.get("user.err.name_required", "Nom complet obligatoire."), None
    if len(password) < 6:
        return t.get("user.err.password_short", "Mot de passe : 6 caracteres minimum."), None
    if User.query.filter(db.func.lower(User.username) == username).first():
        return t.get("user.err.username_taken", "Ce nom d'utilisateur existe deja."), None
    if email and User.query.filter(db.func.lower(User.email) == email).first():
        return t.get("user.err.email_taken", "Ce courriel est deja utilise."), None
    u = User(username=username, full_name=full_name, email=email, phone=phone,
             is_active=is_active, lang="fr", staff_id=person.id if person else None)
    u.set_password(password)
    db.session.add(u)
    db.session.flush()
    log_action("CREATE", "user", resource_id=u.id, detail="Created user '%s'" % username)
    db.session.commit()
    return None, u


@admin_bp.route("/users/new", methods=["GET", "POST"])
@login_required
@super_admin_required
def user_new():
    if request.method == "POST":
        error, user = _create_user()
        if error:
            tpl = "_user_form.html" if is_modal_request() else "admin_user_new.html"
            status = 422 if (error and is_modal_request()) else 200
            return render_template(tpl, error=error, people=_free_people()), status
        flash("success|" + get_t().get("user.created", "Utilisateur cree."))
        if is_modal_request():
            return modal_ok()
        return redirect(url_for("admin.user_edit", user_id=user.id))
    tpl = "_user_form.html" if is_modal_request() else "admin_user_new.html"
    return render_template(tpl, error=None, people=_free_people())


def principal_super_admin():
    """The first super admin ever made: the owner of the platform. He alone
    manages the other super admins; nobody manages him from the app."""
    return User.query.filter_by(is_super_admin=True).order_by(User.id).first()


def is_principal(user=None):
    user = user or current_user
    p = principal_super_admin()
    return bool(p and user.is_authenticated and p.id == user.id)


def _get_managed_user(user_id):
    """A login the current super admin may change: any ordinary user, and --
    for the principal super admin only -- another super admin. Nobody changes
    his own super admin account or the principal's from here."""
    user = db.session.get(User, user_id)
    if not user:
        abort(404)
    if user.is_super_admin and (not is_principal() or user.id == current_user.id):
        abort(404)
    return user


@admin_bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@super_admin_required
def user_edit(user_id):
    user = _get_managed_user(user_id)
    t = get_t()
    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        full_name = (request.form.get("full_name") or "").strip()
        email = (request.form.get("email") or "").strip().lower() or None
        phone = (request.form.get("phone") or "").strip() or None
        person, perr = _read_person_link(user)
        if person is not None:
            full_name, phone = person.name[:120], person.phone
        if perr:
            flash("error|" + perr)
        elif not username or not full_name:
            flash("error|" + t.get("user.err.name_required", "Champs obligatoires manquants."))
        elif User.query.filter(db.func.lower(User.username) == username, User.id != user.id).first():
            flash("error|" + t.get("user.err.username_taken", "Ce nom d'utilisateur existe deja."))
        elif email and User.query.filter(db.func.lower(User.email) == email, User.id != user.id).first():
            flash("error|" + t.get("user.err.email_taken", "Ce courriel est deja utilise."))
        else:
            user.username = username
            user.full_name = full_name
            user.email = email
            user.phone = phone
            user.staff_id = person.id if person else None
            user.is_active = request.form.get("is_active") is not None
            if not user.is_active and user.is_super_admin:
                user.is_super_admin = False   # as when archived from the list
            log_action("UPDATE", "user", resource_id=user.id, detail="Updated user '%s'" % username)
            db.session.commit()
            flash("success|" + t.get("user.updated", "Utilisateur mis a jour."))
            return redirect(url_for("admin.users"))
    # Only active fleets can be newly assigned; existing assignments (below)
    # still show archived fleets so access already granted is preserved.
    fleets = Fleet.query.filter(Fleet.is_active.is_(True)).order_by(Fleet.name).all()
    roles = Role.query.order_by(Role.is_system.desc(), Role.name).all()
    assignments = [
        (db.session.get(Fleet, uf.fleet_id), db.session.get(Role, uf.role_id), uf)
        for uf in UserFleet.query.filter_by(user_id=user.id).order_by(UserFleet.fleet_id).all()
    ]
    return render_template("admin_user_edit.html", user=user, fleets=fleets,
                           roles=roles, assignments=assignments,
                           people=_free_people(user))


@admin_bp.route("/users/<int:user_id>/password", methods=["POST"])
@login_required
@super_admin_required
def user_password(user_id):
    user = _get_managed_user(user_id)
    t = get_t()
    pw = request.form.get("password") or ""
    if len(pw) < 6:
        flash("error|" + t.get("user.err.password_short", "Mot de passe : 6 caracteres minimum."))
    else:
        user.set_password(pw)
        log_action("UPDATE", "user", resource_id=user.id, detail="Reset password")
        db.session.commit()
        flash("success|" + t.get("user.password_reset", "Mot de passe reinitialise."))
    return redirect(url_for("admin.user_edit", user_id=user.id))


@admin_bp.route("/users/<int:user_id>/assign", methods=["POST"])
@login_required
@super_admin_required
def user_assign(user_id):
    user = _get_managed_user(user_id)
    t = get_t()
    fleet_id = request.form.get("fleet_id", type=int)
    role_id = request.form.get("role_id", type=int)
    fleet = db.session.get(Fleet, fleet_id) if fleet_id else None
    role = db.session.get(Role, role_id) if role_id else None
    if not fleet or not role:
        flash("error|" + t.get("user.err.assign", "Choisissez une flotte et un role."))
        return redirect(url_for("admin.user_edit", user_id=user.id))
    # Can't newly assign someone to an archived fleet (unless it's already theirs).
    already = UserFleet.query.filter_by(user_id=user.id, fleet_id=fleet.id).first()
    if not fleet.is_active and not already:
        flash("error|" + t.get("user.err.fleet_archived", "Cette flotte est archivée."))
        return redirect(url_for("admin.user_edit", user_id=user.id))
    uf = already
    if uf:
        uf.role_id = role.id
    else:
        db.session.add(UserFleet(user_id=user.id, fleet_id=fleet.id,
                                 role_id=role.id, assigned_by=current_user.id))
    log_action("UPDATE", "user", resource_id=user.id, fleet_id=fleet.id,
               detail="Assigned %s as %s" % (fleet.name, role.name))
    db.session.commit()
    flash("success|" + t.get("user.assigned", "Acces attribue."))
    return redirect(url_for("admin.user_edit", user_id=user.id))


@admin_bp.route("/users/<int:user_id>/unassign", methods=["POST"])
@login_required
@super_admin_required
def user_unassign(user_id):
    user = _get_managed_user(user_id)
    fleet_id = request.form.get("fleet_id", type=int)
    UserFleet.query.filter_by(user_id=user.id, fleet_id=fleet_id).delete()
    log_action("UPDATE", "user", resource_id=user.id, fleet_id=fleet_id, detail="Removed fleet access")
    db.session.commit()
    flash("success|" + get_t().get("user.unassigned", "Acces retire."))
    return redirect(url_for("admin.user_edit", user_id=user.id))


@admin_bp.route("/users/<int:user_id>/demote", methods=["POST"])
@login_required
@super_admin_required
def user_demote(user_id):
    """The principal takes full access away from another super admin: the
    account becomes an ordinary login, with no access until a role is given
    on a fleet. Its history stays."""
    user = _get_managed_user(user_id)
    t = get_t()
    if not user.is_super_admin:
        return redirect(url_for("admin.user_edit", user_id=user.id))
    user.is_super_admin = False
    log_action("UPDATE", "user", resource_id=user.id,
               detail="Removed super admin from '%s'" % user.username)
    db.session.commit()
    flash("success|" + t["user.demoted"])
    return redirect(url_for("admin.user_edit", user_id=user.id))


@admin_bp.route("/users/<int:user_id>/delete", methods=["POST"])
@login_required
@super_admin_required
def user_delete(user_id):
    """Soft delete: archive (deactivate) the user — keeps their audit trail."""
    user = _get_managed_user(user_id)
    t = get_t()
    user.is_active = False
    # An archived super admin is no super admin any more: reactivated one
    # day, it comes back as an ordinary login, with no access until a role.
    if user.is_super_admin:
        user.is_super_admin = False
        log_action("UPDATE", "user", resource_id=user_id,
                   detail="Removed super admin from '%s'" % user.username)
    log_action("ARCHIVE", "user", resource_id=user_id, detail="Archived user '%s'" % user.username)
    db.session.commit()
    flash("success|" + t.get("user.archived", "Utilisateur archivé."))
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/<int:user_id>/reactivate", methods=["POST"])
@login_required
@super_admin_required
def user_reactivate(user_id):
    user = _get_managed_user(user_id)
    user.is_active = True
    log_action("REACTIVATE", "user", resource_id=user_id, detail="Reactivated user '%s'" % user.username)
    db.session.commit()
    flash("success|" + get_t().get("user.reactivated", "Utilisateur réactivé."))
    return redirect(url_for("admin.users"))


# ── Vehicle categories ──────────────────────────────────────────────────────────

# How a category's daily entries are logged (chosen at creation).
# unit_type is derived: "trips" for "trips", "hours" for the hours_* modes.
CATEGORY_TRACKING = ["trips", "hours", "hours_index"]


def _cat_num(raw, cast):
    raw = (raw or "").strip().replace(",", ".")
    if not raw:
        return None, False
    try:
        return cast(raw), False
    except (TypeError, ValueError):
        return None, True


def _category_usage(cat, fleets=None):
    """Everything still pointing at a category.

    Vehicles and maintenance rules reference it by id, but a fleet lists it by
    code inside a JSON column and a billing rate stores the code as a plain
    string — neither is a foreign key, so the database would happily let a
    still-referenced category go. Hence the explicit check.

    Vehicles, rules and fleets block a delete. Stale rates do not: a rate is
    priced per (fleet × category), so once no fleet carries the category it can
    never be applied again, and it goes with it.

    `fleets` is injectable so the list view resolves them once, not per row.
    """
    fleets = Fleet.query.all() if fleets is None else fleets
    usage = {
        "vehicles": Vehicle.query.filter_by(category_id=cat.id).count(),
        "rules":    MaintenanceRule.query.filter_by(category_id=cat.id).count(),
        "fleets":   [f.name for f in fleets if cat.code in (f.categories or [])],
        "rates":    FleetRate.query.filter_by(category_code=cat.code).count(),
    }
    usage["deletable"] = not (usage["vehicles"] or usage["rules"] or usage["fleets"])
    return usage


@admin_bp.route("/categories")
@login_required
@require_perm("admin.categories")
def categories():
    show_archived = request.args.get("archived") == "1"
    rows = (VehicleCategory.query.filter(VehicleCategory.is_active.is_(not show_archived))
            .order_by(VehicleCategory.sort_order, VehicleCategory.code).all())
    fleets = Fleet.query.all()
    usage = {c.id: _category_usage(c, fleets) for c in rows}
    archived_count = VehicleCategory.query.filter(VehicleCategory.is_active.is_(False)).count()
    return render_template("admin_categories.html", categories=rows, usage=usage,
                           show_archived=show_archived, archived_count=archived_count)


def _save_category(cat):
    t = get_t()
    label = (request.form.get("label") or "").strip()
    label_fr = (request.form.get("label_fr") or "").strip()
    tracking = (request.form.get("tracking") or "").strip()
    if not label or not label_fr:
        return t.get("vcat.err.label_required", "Les libelles sont obligatoires.")
    if tracking not in CATEGORY_TRACKING:
        return t.get("vcat.err.unit_required", "Choisissez une methode de suivi.")
    unit_type = "trips" if tracking == "trips" else "hours"

    creating = cat is None
    if creating:
        code = (request.form.get("code") or "").strip().upper().replace(" ", "_")
        if not code:
            return t.get("vcat.err.code_required", "Le code est obligatoire.")
        if VehicleCategory.query.filter(db.func.upper(VehicleCategory.code) == code).first():
            return t.get("vcat.err.code_taken", "Ce code existe deja.")

    if creating:
        # No manual order field: a new category just appends to the end.
        # Read the max before add() so the half-built row isn't autoflushed.
        next_order = (db.session.query(db.func.max(VehicleCategory.sort_order)).scalar() or 0) + 1
        cat = VehicleCategory(code=code, sort_order=next_order)
        db.session.add(cat)
    cat.label = label
    cat.label_fr = label_fr
    # Optional. Only a drawing that is actually in the folder is kept; anything
    # else posted — a typo, a path — simply leaves the category without one.
    chosen = (request.form.get("default_image") or "").strip()
    cat.default_image = chosen if is_default_image(chosen) else None
    cat.tracking = tracking
    cat.unit_type = unit_type
    db.session.flush()
    log_action("CREATE" if creating else "UPDATE", "vehicle_category", resource_id=cat.id,
               detail="%s category '%s'" % ("Created" if creating else "Updated", cat.code))
    db.session.commit()
    return None


def _render_category_form(cat, error=None):
    tpl = "_category_form.html" if is_modal_request() else "admin_category_form.html"
    status = 422 if (error and is_modal_request()) else 200
    return render_template(tpl, category=cat, tracking_modes=CATEGORY_TRACKING,
                           default_images=available_default_images(), error=error), status


@admin_bp.route("/categories/new", methods=["GET", "POST"])
@login_required
@require_perm("admin.categories")
def category_new():
    if request.method == "POST":
        error = _save_category(None)
        if error:
            return _render_category_form(None, error)
        flash("success|" + get_t().get("vcat.created", "Categorie creee."))
        return modal_ok() if is_modal_request() else redirect(url_for("admin.categories"))
    return _render_category_form(None)


@admin_bp.route("/categories/<int:cat_id>/edit", methods=["GET", "POST"])
@login_required
@require_perm("admin.categories")
def category_edit(cat_id):
    cat = db.session.get(VehicleCategory, cat_id)
    if not cat:
        abort(404)
    if request.method == "POST":
        error = _save_category(cat)
        if error:
            return _render_category_form(cat, error)
        flash("success|" + get_t().get("vcat.updated", "Categorie mise a jour."))
        return modal_ok() if is_modal_request() else redirect(url_for("admin.categories"))
    return _render_category_form(cat)


@admin_bp.route("/categories/<int:cat_id>/delete", methods=["POST"])
@login_required
@require_perm("admin.categories")
def category_delete(cat_id):
    """Soft delete: archive the category (vehicles/fleets keep referencing it)."""
    cat = db.session.get(VehicleCategory, cat_id)
    if not cat:
        abort(404)
    t = get_t()
    cat.is_active = False
    log_action("ARCHIVE", "vehicle_category", resource_id=cat_id, detail="Archived category '%s'" % cat.code)
    db.session.commit()
    flash("success|" + t.get("vcat.archived", "Catégorie archivée."))
    return redirect(url_for("admin.categories"))


@admin_bp.route("/categories/<int:cat_id>/destroy", methods=["POST"])
@login_required
@require_perm("admin.categories")
def category_destroy(cat_id):
    """Hard delete, allowed only while nothing references the category.

    A vehicle keeps a tombstone row when deleted, because its entries and fuel
    movements would otherwise be orphaned. An unused category has no such
    history behind it, so the row genuinely goes and its code frees up.

    The usage check runs again here rather than trusting the button: the list
    page may have been rendered before someone else created a vehicle on it.
    """
    cat = db.session.get(VehicleCategory, cat_id)
    if not cat:
        abort(404)
    t = get_t()
    back = url_for("admin.categories", archived=1) if request.form.get("archived") \
        else url_for("admin.categories")

    usage = _category_usage(cat)
    if not usage["deletable"]:
        flash("error|" + t.get("vcat.err.delete_blocked",
                               "Impossible de supprimer : cette catégorie est utilisée."))
        return redirect(back)

    code = cat.code
    rates = FleetRate.query.filter_by(category_code=code).delete(synchronize_session=False)
    db.session.delete(cat)
    log_action("DELETE", "vehicle_category", resource_id=cat_id,
               detail="Deleted category '%s'%s"
                      % (code, " + %d stale rate(s)" % rates if rates else ""))
    db.session.commit()
    flash("success|" + t.get("vcat.deleted", "Catégorie supprimée."))
    return redirect(back)


@admin_bp.route("/categories/<int:cat_id>/reactivate", methods=["POST"])
@login_required
@require_perm("admin.categories")
def category_reactivate(cat_id):
    cat = db.session.get(VehicleCategory, cat_id)
    if not cat:
        abort(404)
    cat.is_active = True
    log_action("REACTIVATE", "vehicle_category", resource_id=cat_id, detail="Reactivated category '%s'" % cat.code)
    db.session.commit()
    flash("success|" + get_t().get("vcat.reactivated", "Catégorie réactivée."))
    return redirect(url_for("admin.categories"))


# ── Audit log ─────────────────────────────────────────────────────────────────

AUDIT_PER_PAGE = 50


@admin_bp.route("/erreurs")
@login_required
@super_admin_required
def errors():
    """The error journal: every internal error, newest first, each with its
    reference, place, person and trace. Opened with a reference it jumps to
    that one."""
    from models import ErrorEvent
    ref = (request.args.get("ref") or "").strip().upper()
    q = ErrorEvent.query
    if ref:
        q = q.filter(ErrorEvent.ref.ilike("%" + ref + "%"))
    page = request.args.get("page", 1, type=int)
    pagination = q.order_by(ErrorEvent.created_at.desc()).paginate(page=page, per_page=30, error_out=False)
    return render_template("admin_errors.html", events=pagination.items, pagination=pagination, ref=ref)


@admin_bp.route("/audit")
@login_required
@super_admin_required
def audit():
    """Read-only viewer over the AuditLog trail, with filters + pagination."""
    flt = {
        "q":         (request.args.get("q") or "").strip(),
        "action":    (request.args.get("action") or "").strip(),
        "resource":  (request.args.get("resource") or "").strip(),
        "fleet_id":  request.args.get("fleet_id", type=int),
        "date_from": (request.args.get("date_from") or "").strip(),
        "date_to":   (request.args.get("date_to") or "").strip(),
    }
    page = request.args.get("page", 1, type=int)

    query = AuditLog.query
    if flt["q"]:
        query = query.filter(AuditLog.username.ilike("%" + flt["q"] + "%"))
    if flt["action"]:
        query = query.filter(AuditLog.action == flt["action"])
    if flt["resource"]:
        query = query.filter(AuditLog.resource_type == flt["resource"])
    if flt["fleet_id"]:
        query = query.filter(AuditLog.fleet_id == flt["fleet_id"])
    if flt["date_from"]:
        try:
            query = query.filter(AuditLog.timestamp >= datetime.strptime(flt["date_from"], "%Y-%m-%d"))
        except ValueError:
            pass
    if flt["date_to"]:
        try:
            query = query.filter(AuditLog.timestamp < datetime.strptime(flt["date_to"], "%Y-%m-%d") + timedelta(days=1))
        except ValueError:
            pass

    pagination = query.order_by(AuditLog.timestamp.desc()).paginate(
        page=page, per_page=AUDIT_PER_PAGE, error_out=False
    )

    actions   = [a[0] for a in db.session.query(AuditLog.action).distinct().order_by(AuditLog.action).all()]
    resources = [r[0] for r in db.session.query(AuditLog.resource_type).distinct().order_by(AuditLog.resource_type).all()]
    fleets    = Fleet.query.order_by(Fleet.name).all()

    return render_template(
        "admin_audit.html",
        pagination=pagination,
        logs=pagination.items,
        actions=actions,
        resources=resources,
        fleets=fleets,
        fleets_by_id={fl.id: fl for fl in fleets},
        filters=flt,
        has_filters=any(flt.values()),
    )


# ── Settings ──────────────────────────────────────────────────────────────────

# Drives input rendering + validation per setting key. Keys not listed here
# fall back to a free-text input with no validation.
SETTINGS_SCHEMA = {
    "grace_period_minutes": {"type": "number", "min": 0, "max": 1440},
    "currency":             {"type": "select", "options": ["GNF", "USD", "EUR", "XOF"]},
    "default_lang":         {"type": "select", "options": ["fr", "en"]},
}


@admin_bp.route("/settings", methods=["GET", "POST"])
@login_required
@super_admin_required
def settings():
    t = get_t()
    # The invoicing page keeps its own settings (what a bill says about the
    # company), edited there, like the cash box keeps its sites.
    rows = (AppSetting.query.filter(AppSetting.category.notin_(["internal", "facturation"]))
            .order_by(AppSetting.category, AppSetting.key).all())

    if request.method == "POST":
        errors = {}
        for s in rows:
            if s.key not in request.form:
                continue
            raw = (request.form.get(s.key) or "").strip()
            spec = SETTINGS_SCHEMA.get(s.key, {})
            kind = spec.get("type")

            if kind == "number":
                if not raw.lstrip("-").isdigit():
                    errors[s.key] = t.get("setting.err.number", "Valeur numérique invalide.")
                    continue
                n = int(raw)
                lo, hi = spec.get("min"), spec.get("max")
                if (lo is not None and n < lo) or (hi is not None and n > hi):
                    errors[s.key] = t.get("setting.err.range", "Valeur hors limites.")
                    continue
                raw = str(n)
            elif kind == "select":
                if raw not in spec["options"]:
                    errors[s.key] = t.get("setting.err.choice", "Choix invalide.")
                    continue

            s.value = raw
            s.updated_by = current_user.id

        if errors:
            db.session.rollback()
            return render_template(
                "admin_settings.html",
                groups=_settings_groups(rows), schema=SETTINGS_SCHEMA,
                errors=errors, form=request.form,
            )

        log_action("UPDATE", "app_setting", detail="Updated %d settings" % len(rows))
        db.session.commit()
        flash("success|" + t.get("setting.saved", "Paramètres enregistrés."))
        return redirect(url_for("admin.settings"))

    return render_template(
        "admin_settings.html",
        groups=_settings_groups(rows), schema=SETTINGS_SCHEMA,
        errors={}, form=None,
    )


def _settings_groups(rows):
    """Group settings by category, preserving query order within each."""
    grouped = {}
    for s in rows:
        grouped.setdefault(s.category, []).append(s)
    return grouped
