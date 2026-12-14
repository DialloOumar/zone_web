"""SQLAlchemy models for zone_web.

Schema overview (25 tables, grouped):

  Auth & access     User, Fleet, FleetRate, UserFleet, Role, Permission,
                    RolePermission
  Domain            VehicleCategory, Vehicle, Operator
  People            Staff, StaffPosition, Department, StaffContract, StaffDocument,
                    PersonMatchDismissed
  Daily ops         DailyEntry
  Maintenance       MaintenanceRule, MaintenanceRecord, MaintenanceRecordType, Alert
  Money             Expense, CashMovement, CashAccount, Site
  Fuel              Citerne, FuelMovement
  Parts store       Part, PartStoreLevel, StockMovement
  Workflow          PendingChange, AuditLog
  Config            AppSetting
"""
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import declared_attr
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()


_CENT = Decimal("0.01")


def cents(x):
    """Money to two places, from whatever arithmetic made it: an int, a
    float (a quantity, hours) or a Decimal (a stored amount). None stays None."""
    if x is None:
        return None
    if not isinstance(x, Decimal):
        x = Decimal(str(x))
    return x.quantize(_CENT, rounding=ROUND_HALF_UP)


def times(a, b):
    """a × b as money, where one side is a price and the other a quantity,
    hours or a rate of either type."""
    if a is None or b is None:
        return None
    return cents(Decimal(str(a)) * Decimal(str(b)))


# ── Auth & access control ─────────────────────────────────────────────────────


class User(UserMixin, db.Model):
    __tablename__ = "users"
    __table_args__ = (
        db.UniqueConstraint("username", name="uq_users_username"),
        # email is optional and only used for password reset / notifications.
        # When set, it must still be unique so we don't have two users sharing
        # a reset address; the partial uniqueness is handled at insert time.
    )

    id             = db.Column(db.Integer, primary_key=True)
    username       = db.Column(db.String(80),  nullable=False)
    full_name      = db.Column(db.String(120), nullable=False)
    email          = db.Column(db.String(120), nullable=True)            # optional
    phone          = db.Column(db.String(30),  nullable=True)            # optional; printed on the bills they issue
    # Their stamp: the word in the middle ("Logistique"), the phone on the
    # lower arc, and the strokes of their signature as a transparent PNG,
    # laid over the stamp on the sheets they sign.
    stamp_label    = db.Column(db.String(40),  nullable=True)
    stamp_phone    = db.Column(db.String(30),  nullable=True)
    signature_png  = db.Column(db.LargeBinary, nullable=True)
    signature_at   = db.Column(db.DateTime,    nullable=True)
    # Where the strokes sit on the stamp, as the person set them: a shift in
    # stamp units (the stamp is 300 wide) and a size in percent.
    sig_dx         = db.Column(db.Integer,     nullable=False, default=0)
    sig_dy         = db.Column(db.Integer,     nullable=False, default=0)
    sig_scale      = db.Column(db.Integer,     nullable=False, default=100)
    stamp_color    = db.Column(db.String(7),   nullable=True)    # ink of the stamp itself, #rrggbb; empty = the stamp's blue
    sig_color      = db.Column(db.String(7),   nullable=True)    # ink of the strokes; empty = same as the stamp
    password_hash  = db.Column(db.String(256), nullable=False)
    # The one super admin flag — exactly one row in the table has it set to True.
    # Bootstrapped via the seed-super-admin CLI command, never editable in the UI.
    is_super_admin = db.Column(db.Boolean, nullable=False, default=False)
    lang           = db.Column(db.String(5),  nullable=False, default="fr")
    is_active      = db.Column(db.Boolean,    nullable=False, default=True)
    # When the user finished/skipped the first-login welcome guide (null = not yet).
    tour_seen_at   = db.Column(db.DateTime,   nullable=True)
    created_at     = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)
    # The employee this login belongs to. Then full_name and phone are copied
    # from the person's file and follow it; null = somebody from outside (the
    # owner, a client's contact) whose name is typed here.
    staff_id       = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=True, unique=True)

    person = db.relationship("Staff", back_populates="login", foreign_keys=[staff_id])

    # UserFleet has two FKs pointing at users (user_id and assigned_by), so the
    # back relationship must say which one is the "owner" side.
    user_fleets = db.relationship(
        "UserFleet",
        back_populates="user",
        foreign_keys="UserFleet.user_id",
        cascade="all, delete-orphan",
    )

    def set_password(self, raw):
        self.password_hash = generate_password_hash(raw)

    def check_password(self, raw):
        return check_password_hash(self.password_hash, raw)


class Fleet(db.Model):
    """An admin-defined logical grouping of vehicle categories.

    Fleets are how staff access is scoped — a UserFleet row grants a user a
    role inside one fleet. Categories belong to exactly one fleet for now;
    a category list lives in `categories` as JSON for flexibility.
    """
    __tablename__ = "fleets"

    id          = db.Column(db.Integer, primary_key=True)
    name        = db.Column(db.String(80),  nullable=False, unique=True)
    slug        = db.Column(db.String(40),  nullable=False, unique=True)
    description = db.Column(db.String(255), nullable=True)
    # JSON list of VehicleCategory.code strings, e.g. ["BUS", "MINIBUS", "NAVETTE"]
    categories  = db.Column(db.JSON,        nullable=False, default=list)
    is_active   = db.Column(db.Boolean,     nullable=False, default=True)  # soft delete = archive
    created_at  = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)


class FleetRate(db.Model):
    """Dated billing rate (GNF per worked unit) for a (fleet/client × category).

    A fleet models the client, so two clients can bill different rates for the
    same machine type. Rates are append-only history: changing a price inserts
    a new row with a new effective_from instead of overwriting, so a past month
    can be re-billed at the price that applied then. The rate in force on a date
    is the row with the greatest effective_from <= that date.
    """
    __tablename__ = "fleet_rates"

    id             = db.Column(db.Integer,    primary_key=True)
    fleet_id       = db.Column(db.Integer,    db.ForeignKey("fleets.id"), nullable=False)
    category_code  = db.Column(db.String(30), nullable=False)
    rate_per_unit  = db.Column(db.Numeric(18, 2),    nullable=False)              # GNF per trip / hour
    effective_from = db.Column(db.String(10), nullable=False)             # YYYY-MM-DD
    created_at     = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)
    created_by     = db.Column(db.Integer,    db.ForeignKey("users.id"), nullable=True)

    fleet = db.relationship("Fleet")


class Role(db.Model):
    """A bundle of permissions, optionally with approval power.

    is_system roles ship with the app and cannot be deleted; custom roles
    can be created on the fly via /admin/roles.
    can_approve grants reviewer power on the assigned fleet (replaces the
    older "is_admin" naming to keep the word "admin" exclusively for
    super admin).
    """
    __tablename__ = "roles"

    id          = db.Column(db.Integer, primary_key=True)
    name        = db.Column(db.String(80),  nullable=False, unique=True)
    slug        = db.Column(db.String(40),  nullable=False, unique=True)
    description = db.Column(db.String(255), nullable=True)
    is_system   = db.Column(db.Boolean,     nullable=False, default=False)
    can_approve = db.Column(db.Boolean,     nullable=False, default=False)
    # Who signs a purchase order: the two signatures on the company's paper
    # bon de commande. A holder of a role with the box gives that approval.
    approves_logistics = db.Column(db.Boolean, nullable=False, default=False)
    approves_finance   = db.Column(db.Boolean, nullable=False, default=False)
    # The third, the gerant's, after finance. While no role has this box,
    # finance's signature approves the order alone.
    approves_manager   = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    # Who validates the month's pay. While no role has the box, whoever
    # prepares the pay closes it alone.
    approves_payroll   = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    is_active   = db.Column(db.Boolean,     nullable=False, default=True)  # soft delete = archive
    created_by  = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at  = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    role_permissions = db.relationship("RolePermission", back_populates="role", cascade="all, delete-orphan")


class Permission(db.Model):
    """Master catalogue of permissible (resource × action) pairs.

    Seeded by `flask seed-permissions` from a fixed list in app.py — never
    edited by users. The role config UI groups them by `category` for the
    permission grid layout.
    """
    __tablename__ = "permissions"

    id       = db.Column(db.Integer, primary_key=True)
    key      = db.Column(db.String(64),  nullable=False, unique=True)  # e.g. "vehicle.edit"
    label    = db.Column(db.String(120), nullable=False)
    category = db.Column(db.String(50),  nullable=False)               # UI group: "Vehicles", "Reports", "Admin"
    resource = db.Column(db.String(40),  nullable=False)               # "vehicle"
    action   = db.Column(db.String(40),  nullable=False)               # "edit"


class RolePermission(db.Model):
    """Join table: which permissions a role has, and whether they're direct
    or require approval.

    Absence of a row means "Cannot" — the action is forbidden.
    requires_approval=False → Direct (action applies immediately).
    requires_approval=True  → Approval (action queues into PendingChange).
    """
    __tablename__ = "role_permissions"

    role_id           = db.Column(db.Integer, db.ForeignKey("roles.id"),       primary_key=True)
    permission_id     = db.Column(db.Integer, db.ForeignKey("permissions.id"), primary_key=True)
    requires_approval = db.Column(db.Boolean, nullable=False, default=False)

    role       = db.relationship("Role",       back_populates="role_permissions")
    permission = db.relationship("Permission")


class UserFleet(db.Model):
    """Who has which role in which fleet."""
    __tablename__ = "user_fleets"

    user_id     = db.Column(db.Integer, db.ForeignKey("users.id"),  primary_key=True)
    fleet_id    = db.Column(db.Integer, db.ForeignKey("fleets.id"), primary_key=True)
    role_id     = db.Column(db.Integer, db.ForeignKey("roles.id"),  nullable=False)
    assigned_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    assigned_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    user  = db.relationship("User",  back_populates="user_fleets", foreign_keys=[user_id])
    fleet = db.relationship("Fleet")
    role  = db.relationship("Role")


# ── Domain ────────────────────────────────────────────────────────────────────


class ErrorEvent(db.Model):
    """One unhandled error, as the super admin reads it: the reference the
    user was shown, where it happened, who was there, and the traceback.
    Pruned after ninety days."""
    __tablename__ = "error_events"

    id         = db.Column(db.Integer,     primary_key=True)
    ref        = db.Column(db.String(12),  nullable=False, unique=True)    # ERR-7F3A2C
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow, index=True)
    method     = db.Column(db.String(8),   nullable=False)
    path       = db.Column(db.String(300), nullable=False)
    user_id    = db.Column(db.Integer,     nullable=True)
    username   = db.Column(db.String(80),  nullable=True)
    message    = db.Column(db.String(300), nullable=False)
    traceback  = db.Column(db.Text,        nullable=False)
    form_keys  = db.Column(db.String(300))                   # the fields posted, never their values


class VehicleStatusChange(db.Model):
    """One change of a machine's working state: from what to what, since
    when, who said so and why. The machine's page reads its timeline here
    and the analyses count the days out of service from it."""
    __tablename__ = "vehicle_status_changes"

    id          = db.Column(db.Integer,     primary_key=True)
    vehicle_id  = db.Column(db.Integer,     db.ForeignKey("vehicles.id"), nullable=False, index=True)
    from_status = db.Column(db.String(12),  nullable=False)
    to_status   = db.Column(db.String(12),  nullable=False)
    date        = db.Column(db.String(10),  nullable=False, index=True)   # YYYY-MM-DD, since when
    note        = db.Column(db.String(255))
    changed_by  = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at  = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    vehicle = db.relationship("Vehicle", backref=db.backref("status_changes", order_by="VehicleStatusChange.date.desc(), VehicleStatusChange.id.desc()", cascade="all, delete-orphan"))
    author  = db.relationship("User", foreign_keys=[changed_by])


class VehicleCategory(db.Model):
    """Master list of vehicle types (Bus, Minibus, Camion TSF, …).

    Each category fixes the unit (`trips` for passenger / transport, `hours`
    for trucks and machines) and a default baseline fuel consumption per
    unit. Individual vehicles can override via Vehicle.baseline_l_per_unit_override.
    """
    __tablename__ = "vehicle_categories"

    id                          = db.Column(db.Integer, primary_key=True)
    code                        = db.Column(db.String(30),  nullable=False, unique=True)  # "BUS", "CAMION_TSF"
    label                       = db.Column(db.String(80),  nullable=False)               # EN label
    label_fr                    = db.Column(db.String(80),  nullable=False)               # FR label
    unit_type                   = db.Column(db.String(10),  nullable=False)               # "trips" | "hours" (derived from tracking)
    # How a daily entry is logged for this category — chosen at creation:
    #   "trips"        → enter a trip count
    #   "hours"        → enter hours worked directly
    #   "hours_index"  → enter hour-meter index start/end; hours = end - start
    tracking                    = db.Column(db.String(20),  nullable=False, default="trips")
    default_baseline_l_per_unit = db.Column(db.Float,       nullable=True)                # L/trip or L/hour
    default_cost_per_unit       = db.Column(db.Numeric(18, 2),     nullable=True)                # GNF per unit, for perte d'exploitation
    icon                        = db.Column(db.String(30),  nullable=True)
    # Optional: a drawing from static/images/vehicle-defaults/ (the file name),
    # for vehicles of this category that have no photo of their own.
    default_image               = db.Column(db.String(80),  nullable=True)
    sort_order                  = db.Column(db.Integer,     nullable=False, default=0)
    is_active                   = db.Column(db.Boolean,     nullable=False, default=True)  # soft delete = archive


class Vehicle(db.Model):
    __tablename__ = "vehicles"
    # Code is unique only among LIVE rows (not soft-deleted), so the code of a
    # deleted machine can be reused. A partial unique index enforces this at the
    # DB level on both SQLite and Postgres.
    __table_args__ = (
        db.Index("uq_vehicles_code_live", "code", unique=True,
                 sqlite_where=db.text("deleted_at IS NULL"),
                 postgresql_where=db.text("deleted_at IS NULL")),
    )

    id                            = db.Column(db.Integer, primary_key=True)
    code                          = db.Column(db.String(30), nullable=False)
    category_id                   = db.Column(db.Integer,   db.ForeignKey("vehicle_categories.id"), nullable=False)
    fleet_id                      = db.Column(db.Integer,   db.ForeignKey("fleets.id"),             nullable=False)
    description                   = db.Column(db.String(200), nullable=True)
    # Where the machine works: one of the sites the super admin keeps.
    site_id                       = db.Column(db.Integer,   db.ForeignKey("sites.id"), nullable=True)
    baseline_l_per_unit_override  = db.Column(db.Float,     nullable=True)
    tonnage                       = db.Column(db.Float,     nullable=True)   # tonnes
    cost_per_unit_override        = db.Column(db.Numeric(18, 2),   nullable=True)
    # Optional default driver — a real link to a registered Operator (same
    # fleet), used to pre-fill the conducteur on a new daily entry.
    default_operator_id           = db.Column(db.Integer,   db.ForeignKey("operators.id"), nullable=True)
    # The supplier this machine is leased from, when it is not the company's
    # own. One lessor at a time, so the link lives here and not in a table of
    # pairs. Its daily entries are what that supplier's bill is checked against.
    supplier_id                   = db.Column(db.Integer,   db.ForeignKey("suppliers.id"), nullable=True)
    # The client it works for, when placed with one. Its rate lives in
    # ClientRate, dated; the machine itself only knows where it is now.
    client_id                     = db.Column(db.Integer,   db.ForeignKey("clients.id"), nullable=True)
    is_active                     = db.Column(db.Boolean,   nullable=False, default=True)
    # The machine's working state while it is in the fleet: at work, in
    # the workshop on purpose, or broken and waiting. Inactive is another
    # thing: out of the fleet. Each change is kept (VehicleStatusChange) so
    # the time out of service can be counted.
    status                        = db.Column(db.String(12), nullable=False, default="active", server_default="active", index=True)
    status_since                  = db.Column(db.String(10), nullable=True)   # YYYY-MM-DD
    # Soft delete beyond archive: set = the machine is gone from every UI, its
    # code is freed for reuse, but the row stays so history isn't orphaned.
    deleted_at                    = db.Column(db.DateTime,  nullable=True)
    photo_key                     = db.Column(db.String(200), nullable=True)   # S3 object key of the vehicle photo
    created_at                    = db.Column(db.DateTime,  nullable=False, default=datetime.utcnow)
    created_by                    = db.Column(db.Integer,   db.ForeignKey("users.id"), nullable=True)

    category         = db.relationship("VehicleCategory")
    fleet            = db.relationship("Fleet")
    default_operator = db.relationship("Operator", foreign_keys=[default_operator_id])
    site_ref         = db.relationship("Site")
    supplier         = db.relationship("Supplier", back_populates="machines")
    client           = db.relationship("Client", back_populates="machines")
    # The machine's papers (carte grise, assurance...), newest first.
    documents        = db.relationship("VehicleDocument", back_populates="vehicle",
                                       order_by="VehicleDocument.created_at.desc()",
                                       cascade="all, delete-orphan")

    @property
    def site(self):
        """The site's name, which is all the screens show."""
        return self.site_ref.name if self.site_ref else None

    @site.setter
    def site(self, value):
        """A name, from an approval asked when the site was typed: the site of
        that name, if the list has it."""
        name = " ".join((value or "").split())
        found = (Site.query.filter(db.func.lower(Site.name) == name.lower()).first()
                 if name else None)
        self.site_id = found.id if found else None

    @property
    def effective_baseline(self):
        return self.baseline_l_per_unit_override or (self.category and self.category.default_baseline_l_per_unit)

    @property
    def effective_cost_per_unit(self):
        return self.cost_per_unit_override or (self.category and self.category.default_cost_per_unit)


class Operator(db.Model):
    """A person who drives for a fleet: nothing more than the pair.

    Who the driver is -- name, phone, licence -- lives on their Staff row, the
    one place a person exists. This row only says "this person drives for this
    fleet, and still does": it is what the pointing dropdowns list, and what a
    vehicle's default driver points at. A driver on two fleets is two rows and
    one person.

    DailyEntry and its kin link the driver's file itself (DriverLink), so a
    renamed person keeps his history.
    """
    __tablename__ = "operators"
    __table_args__ = (
        db.UniqueConstraint("fleet_id", "staff_id", name="uq_operators_fleet_staff"),
    )

    id              = db.Column(db.Integer, primary_key=True)
    fleet_id        = db.Column(db.Integer, db.ForeignKey("fleets.id"), nullable=False)
    staff_id        = db.Column(db.Integer, db.ForeignKey("staff.id"),  nullable=False, index=True)
    is_active       = db.Column(db.Boolean,     nullable=False, default=True)
    created_at      = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)
    created_by      = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)

    fleet  = db.relationship("Fleet")
    person = db.relationship("Staff", back_populates="drives")

    # Read through to the person, so every dropdown and list that showed the
    # driver's own columns keeps working unchanged.
    @property
    def name(self):
        return self.person.name if self.person else ""

    @property
    def phone(self):
        return self.person.phone if self.person else None

    @property
    def license_number(self):
        return self.person.license_number if self.person else None

    @property
    def notes(self):
        return self.person.note if self.person else None

    @classmethod
    def active_query(cls, fleet_ids=None):
        """Drivers offered on a form: the link and the person both active,
        sorted by the person's name. fleet_ids None = every fleet."""
        q = (cls.query.join(Staff, cls.staff_id == Staff.id)
             .filter(cls.is_active.is_(True), Staff.is_active.is_(True)))
        if fleet_ids is not None:
            q = q.filter(cls.fleet_id.in_(fleet_ids))
        return q.order_by(Staff.last_name, Staff.first_name)


# ── Personnel (the seed of an HR module) ─────────────────────────────────────


class StaffPosition(db.Model):
    """What someone does: mécanicien, magasinier, gardien.

    A short list kept by hand rather than free text on each person, for the
    reason sites are a list: "all the mechanics" has to be a filter, and typed
    by hand the same job ends up spelled three ways.
    """
    __tablename__ = "staff_positions"

    id         = db.Column(db.Integer,     primary_key=True)
    name       = db.Column(db.String(80),  nullable=False, unique=True)
    sort_order = db.Column(db.Integer,     nullable=False, default=0)
    is_active  = db.Column(db.Boolean,     nullable=False, default=True)
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)


class Department(db.Model):
    """Where someone works in the company: Logistique, Finance, RH, HSSE. A
    short list kept by hand, like the positions, so "all of Logistique" is a
    filter rather than a search through text spelled three ways."""
    __tablename__ = "departments"

    id         = db.Column(db.Integer,     primary_key=True)
    name       = db.Column(db.String(80),  nullable=False, unique=True)
    sort_order = db.Column(db.Integer,     nullable=False, default=0)
    is_active  = db.Column(db.Boolean,     nullable=False, default=True)
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)


class Staff(db.Model):
    """A person: the one place anybody working on the ground exists.

    Two kinds. An employee is on the company's payroll and carries the full
    file (identity, position, CNSS); contracts, leave and pay hang off this row
    later. An external driver works for a subcontractor or a client and only
    carries what the pointing needs: name, phone, company, licence.

    A driver is not a list of his own: the fleets he drives for are Operator
    rows pointing here. A login belongs to an employee through User.staff_id;
    somebody with a login who is not an employee has no row here at all.
    """
    __tablename__ = "staff"
    __table_args__ = (
        # Two people may share a surname, and two may share a given name; the
        # pair is what has to be unique.
        db.UniqueConstraint("last_name", "first_name", name="uq_staff_last_first"),
    )

    id          = db.Column(db.Integer,     primary_key=True)
    # Kept apart rather than as one line of text: a list of people is sorted and
    # searched by surname, and neither is possible once the two are run together.
    last_name   = db.Column(db.String(80),  nullable=False)
    # Optional, because somebody known by a single name should not be blocked
    # from being recorded at all.
    first_name  = db.Column(db.String(80))
    position_id = db.Column(db.Integer,     db.ForeignKey("staff_positions.id"), nullable=True)
    phone       = db.Column(db.String(30))
    # The number the company knows them by, when it uses one.
    matricule   = db.Column(db.String(40))
    hired_on    = db.Column(db.String(10))            # YYYY-MM-DD
    note        = db.Column(db.String(255))
    # Someone who leaves is archived, never deleted: the costs recorded against
    # them have to keep naming them.
    is_active   = db.Column(db.Boolean,     nullable=False, default=True)

    kind              = db.Column(db.String(10), nullable=False, default="employee",
                                  server_default="employee")   # employee | external
    # Identity
    sex               = db.Column(db.String(1))      # M | F
    birth_date        = db.Column(db.String(10))     # YYYY-MM-DD
    birth_place       = db.Column(db.String(80))
    nationality       = db.Column(db.String(60))
    id_number         = db.Column(db.String(60))     # CNI, passport...
    photo_key         = db.Column(db.String(200))    # S3 key
    # Contact
    address           = db.Column(db.String(200))
    emergency_name    = db.Column(db.String(120))
    emergency_phone   = db.Column(db.String(30))
    # Work (employees)
    site_id           = db.Column(db.Integer, db.ForeignKey("sites.id"), nullable=True)
    department_id     = db.Column(db.Integer, db.ForeignKey("departments.id"), nullable=True)
    cnss_number       = db.Column(db.String(40))
    # Declared to the CNSS and the tax office: only they get a payslip with
    # CNSS and RTS worked out; the others are paid on the salary list alone.
    declared          = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    category          = db.Column(db.String(20))     # the pay grade on the payslip
    marital_status    = db.Column(db.String(12))     # celibataire | marie | divorce | veuf
    children          = db.Column(db.Integer)
    # How the pay reaches him: a transfer to his bank account, Orange Money,
    # or cash in hand. The account is kept in the parts the bank's transfer
    # file asks for (bank code from the bank, then branch, number, key).
    pay_method        = db.Column(db.String(12))     # transfer | mobile | cash
    bank_id           = db.Column(db.Integer, db.ForeignKey("banks.id"), nullable=True)
    bank_branch       = db.Column(db.String(10))     # code agence
    bank_account      = db.Column(db.String(30))     # n° de compte
    bank_key          = db.Column(db.String(4))      # clé RIB
    mobile_money      = db.Column(db.String(30))     # the Orange Money number
    # External drivers: who they work for.
    company           = db.Column(db.String(120))
    # Driving
    license_number     = db.Column(db.String(40))
    license_categories = db.Column(db.String(40))
    license_expires    = db.Column(db.String(10))    # YYYY-MM-DD

    created_by  = db.Column(db.Integer,  db.ForeignKey("users.id"), nullable=True)
    created_at  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    position   = db.relationship("StaffPosition")
    department = db.relationship("Department")
    bank       = db.relationship("Bank")
    site       = db.relationship("Site")
    drives    = db.relationship("Operator", back_populates="person")
    documents = db.relationship("StaffDocument", back_populates="person",
                                order_by="StaffDocument.created_at",
                                cascade="all, delete-orphan")
    contracts = db.relationship("StaffContract", back_populates="person",
                                order_by="StaffContract.start_date.desc()",
                                cascade="all, delete-orphan")
    salaries  = db.relationship("StaffSalary", back_populates="person",
                                order_by="StaffSalary.effective_on.desc()",
                                cascade="all, delete-orphan")
    login     = db.relationship("User", back_populates="person", uselist=False,
                                foreign_keys="User.staff_id")

    @property
    def is_employee(self):
        return self.kind != "external"

    @property
    def current_contract(self):
        """The contract in force (or whose end passed without being closed),
        else the next one to start. Contracts come newest first."""
        states = [(c, c.state()) for c in self.contracts]
        for c, st in states:
            if st in ("active", "expired"):
                return c
        upcoming = [c for c, st in states if st == "upcoming"]
        return upcoming[-1] if upcoming else None

    def salary_on(self, day=None):
        """The salary line in force on a day (today by default): the last one
        dated on or before it. A month is always paid on the salary of its own
        time, so a raise never rewrites the months before it."""
        day = day or date.today()
        if not isinstance(day, str):
            day = day.isoformat()
        for s in self.salaries:          # newest first
            if s.effective_on <= day:
                return s
        return None

    @property
    def current_salary(self):
        return self.salary_on()

    @property
    def rib(self):
        """The bank account written whole, as on a RIB: bank code, branch,
        number, key. None until the number is known."""
        if not self.bank_account:
            return None
        parts = [self.bank.code if self.bank and self.bank.code else None,
                 self.bank_branch, self.bank_account, self.bank_key]
        return " ".join(p for p in parts if p)

    @property
    def initials(self):
        """Two letters for the round badge where there is no photo."""
        last = (self.last_name or "").split()
        first = (self.first_name or "").split()
        if last and first:
            return (last[0][0] + first[0][0]).upper()
        words = last or first
        if not words:
            return "?"
        if len(words) == 1:
            return words[0][:2].upper()
        return (words[0][0] + words[1][0]).upper()

    @property
    def active_fleets(self):
        return sorted((o.fleet for o in self.drives if o.is_active and o.fleet),
                      key=lambda f: f.name)

    @property
    def name(self):
        """Surname then given name, which is the order a list of people is read
        in here. Everything on screen asks for this rather than the two halves,
        so how a person is written stays decided in one place."""
        return " ".join(part for part in (self.last_name, self.first_name) if part)


class StaffContract(db.Model):
    """An employee's contract: its kind and its dates.

    One is in force at a time. A new one (a renewal) closes the one before it
    the day before it starts, so the list is the history of the person's
    contracts. Neither the position nor the salary is kept here: the position
    stays on the person's file and the salary in its own dated history
    (StaffSalary), so each is written in one place only.
    """
    __tablename__ = "staff_contracts"

    KINDS = ("cdi", "cdd", "stage", "freelance")
    # Kinds that end on a date of their own.
    DATED = ("cdd", "stage")
    END_REASONS = ("fin", "renouvele", "demission", "licenciement", "fin_essai", "autre")

    id           = db.Column(db.Integer, primary_key=True)
    staff_id     = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=False, index=True)
    kind         = db.Column(db.String(12), nullable=False)
    start_date   = db.Column(db.String(10), nullable=False)    # YYYY-MM-DD
    end_date     = db.Column(db.String(10))                    # planned end (CDD, stage)
    trial_end    = db.Column(db.String(10))                    # end of the trial period
    # Set when the contract stopped: on its planned end, early, or replaced.
    ended_on     = db.Column(db.String(10))
    end_reason   = db.Column(db.String(20))
    file_key     = db.Column(db.String(200))                   # the signed contract, scanned
    file_type    = db.Column(db.String(60))
    note         = db.Column(db.String(255))
    created_by   = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    person = db.relationship("Staff", back_populates="contracts")

    def state(self, today=None):
        """upcoming | active | expired (its end date passed, not closed) | ended.

        A contract closed on a day still to come -- renewed ahead of its end --
        is in force until that day."""
        today = (today or date.today()).isoformat()
        if self.start_date > today:
            return "upcoming"
        if self.ended_on:
            return "ended" if self.ended_on < today else "active"
        if self.end_date and self.end_date < today:
            return "expired"
        return "active"

    def days_left(self, today=None):
        """Days until its planned end, for a dated contract nobody has closed
        or renewed yet -- the one worth a warning."""
        if not self.end_date or self.ended_on:
            return None
        end = datetime.strptime(self.end_date, "%Y-%m-%d").date()
        return (end - (today or date.today())).days

    def trial_days_left(self, today=None):
        if not self.trial_end or self.ended_on:
            return None
        end = datetime.strptime(self.trial_end, "%Y-%m-%d").date()
        return (end - (today or date.today())).days


class StaffSalary(db.Model):
    """From this day on, this person's base salary is this much.

    The lines are the salary's progression; the salary of any day is the last
    line dated on or before it (Staff.salary_on). A raise is a new line dated
    when it applies -- never an edit of the old figure -- so the months behind
    it keep the salary they were paid on.
    """
    __tablename__ = "staff_salaries"
    __table_args__ = (
        db.UniqueConstraint("staff_id", "effective_on", name="uq_staff_salary_day"),
    )

    REASONS = ("embauche", "augmentation", "promotion", "renouvellement", "correction", "autre")

    id           = db.Column(db.Integer, primary_key=True)
    staff_id     = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=False, index=True)
    effective_on = db.Column(db.String(10), nullable=False)    # YYYY-MM-DD
    amount       = db.Column(db.Numeric(18, 2), nullable=False)       # GNF a month
    reason       = db.Column(db.String(20), nullable=False)
    # The contract it was given with, when typed on a new contract's form: a
    # contract deleted as a mistake takes its salary line with it.
    contract_id  = db.Column(db.Integer, db.ForeignKey("staff_contracts.id"), nullable=True)
    note         = db.Column(db.String(255))
    created_by   = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    person = db.relationship("Staff", back_populates="salaries")
    allowances = db.relationship("StaffSalaryAllowance", back_populates="salary",
                                 cascade="all, delete-orphan")

    def allowance(self, allowance_id):
        """This line's amount for one allowance, 0 when it has none."""
        return next((a.amount for a in self.allowances if a.allowance_id == allowance_id), 0)

    @property
    def gross(self):
        """Base salary plus every allowance on the line."""
        return self.amount + sum(a.amount for a in self.allowances)

    def state(self, today=None):
        """current | upcoming | past."""
        today = (today or date.today()).isoformat()
        if self.effective_on > today:
            return "upcoming"
        cur = self.person.salary_on(today)
        return "current" if cur is not None and cur.id == self.id else "past"


class Bank(db.Model):
    """A bank the employees are paid into, written one way only: the salary
    list once had "VISTA-GUI" and "VISTAGUI" side by side. Its code is the
    first part of a RIB and of the transfer file sent to the company's bank."""
    __tablename__ = "banks"

    id         = db.Column(db.Integer, primary_key=True)
    name       = db.Column(db.String(80), nullable=False, unique=True)
    code       = db.Column(db.String(10))                # code banque
    is_active  = db.Column(db.Boolean, nullable=False, default=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)


class PayAllowance(db.Model):
    """Something paid on top of the base salary, kept by the super admin with
    what the law does with it -- whether it is taxed (RTS), whether the CNSS
    is due on it -- and the account of the plan it is charged to.

    Two kinds: an allowance is paid every month and dated with the salary
    line (transport, housing...); a bonus is paid once, by the cash box,
    and goes on the payslip of the month it is given for."""
    __tablename__ = "pay_allowances"

    KINDS = ("allowance", "bonus")

    id         = db.Column(db.Integer, primary_key=True)
    name       = db.Column(db.String(80), nullable=False, unique=True)
    kind       = db.Column(db.String(10), nullable=False, default="allowance", server_default="allowance")
    taxable    = db.Column(db.Boolean, nullable=False, default=False)
    cnss       = db.Column(db.Boolean, nullable=False, default=True)
    ledger_code = db.Column(db.String(12))
    is_active  = db.Column(db.Boolean, nullable=False, default=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)


class StaffSalaryAllowance(db.Model):
    """One allowance on a salary line: dated with it, so a change of
    allowance is a new line too and the months before it stay as paid."""
    __tablename__ = "staff_salary_allowances"
    __table_args__ = (
        db.UniqueConstraint("salary_id", "allowance_id", name="uq_salary_allowance"),
    )

    id           = db.Column(db.Integer, primary_key=True)
    salary_id    = db.Column(db.Integer, db.ForeignKey("staff_salaries.id"), nullable=False, index=True)
    allowance_id = db.Column(db.Integer, db.ForeignKey("pay_allowances.id"), nullable=False)
    amount       = db.Column(db.Numeric(18, 2), nullable=False)        # GNF a month

    salary    = db.relationship("StaffSalary", back_populates="allowances")
    allowance = db.relationship("PayAllowance")


class PaySetting(db.Model):
    """The law's figures for pay, from a day on: CNSS rates, ceiling and
    floor, the RTS scale, the employer's taxes.

    A change of law is a new version dated when it applies, never an edit of
    the old one, so a month is always worked out with the figures of its own
    time (PaySetting.on).
    """
    __tablename__ = "pay_settings"

    id                  = db.Column(db.Integer, primary_key=True)
    effective_on        = db.Column(db.String(10), nullable=False, unique=True)   # YYYY-MM-DD
    # Rates in percent: 5 means 5 %.
    cnss_employee_rate  = db.Column(db.Numeric(6, 3), nullable=False)
    cnss_employer_rate  = db.Column(db.Numeric(6, 3), nullable=False)
    cnss_ceiling        = db.Column(db.Numeric(18, 2))          # GNF a month, none = no ceiling
    cnss_floor          = db.Column(db.Numeric(18, 2))          # GNF a month, none = no floor
    vf_rate             = db.Column(db.Numeric(6, 3), nullable=False, default=0)   # versement forfaitaire
    ta_rate             = db.Column(db.Numeric(6, 3), nullable=False, default=0)   # taxe d'apprentissage
    note                = db.Column(db.String(255))
    created_by          = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at          = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    brackets = db.relationship("PayRtsBracket", back_populates="setting",
                               order_by="PayRtsBracket.lower",
                               cascade="all, delete-orphan")

    @classmethod
    def on(cls, day):
        """The version in force on a day (YYYY-MM-DD), or None."""
        return (cls.query.filter(cls.effective_on <= day)
                .order_by(cls.effective_on.desc()).first())


class PayRtsBracket(db.Model):
    """One step of the RTS scale: from this monthly amount up to the next
    step's, this rate."""
    __tablename__ = "pay_rts_brackets"

    id         = db.Column(db.Integer, primary_key=True)
    setting_id = db.Column(db.Integer, db.ForeignKey("pay_settings.id"), nullable=False, index=True)
    lower      = db.Column(db.Numeric(18, 2), nullable=False)      # GNF a month
    rate       = db.Column(db.Numeric(6, 3), nullable=False)  # percent

    setting = db.relationship("PaySetting", back_populates="brackets")


class PayRun(db.Model):
    """The pay of one month, for every employee paid that month.

        draft      -- being prepared: worked out afresh from the files, the
                      salary lines, the cash box's advances and bonuses, and
                      the month's adjustments, every time it is opened
        submitted  -- handed to whoever validates the pay (a role with the
                      "approves_payroll" box); nothing can change meanwhile
        validated  -- locked: each employee's figures are frozen in a
                      PayRunLine, and the payslips, the salary list and the
                      profitability read those, never a fresh reckoning

    Sent back, a submitted month is a draft again.
    """
    __tablename__ = "pay_runs"

    STATES = ("draft", "submitted", "validated")

    id           = db.Column(db.Integer, primary_key=True)
    month        = db.Column(db.String(7), nullable=False, unique=True)     # YYYY-MM
    status       = db.Column(db.String(12), nullable=False, default="draft", index=True)
    note         = db.Column(db.String(255))      # why it was sent back, last time
    created_by   = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    submitted_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    submitted_at = db.Column(db.DateTime)
    validated_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    validated_at = db.Column(db.DateTime)
    # The transfers to the bank: from which company account, and -- once the
    # bank has carried them out -- the day, the total that left the account
    # and the bank's reference. Set by "virement effectué"; the account's
    # statement in Comptes shows it from then on.
    pay_account_id     = db.Column(db.Integer, db.ForeignKey("cash_accounts.id"), nullable=True)
    transfer_on        = db.Column(db.String(10))
    transfer_total     = db.Column(db.Integer)
    transfer_reference = db.Column(db.String(60))
    transfer_by        = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    pay_account = db.relationship("CashAccount")
    adjustments = db.relationship("PayRunAdjustment", back_populates="run",
                                  cascade="all, delete-orphan",
                                  order_by="PayRunAdjustment.id")
    lines       = db.relationship("PayRunLine", back_populates="run",
                                  cascade="all, delete-orphan")
    preparer    = db.relationship("User", foreign_keys=[created_by])
    submitter   = db.relationship("User", foreign_keys=[submitted_by])
    validator   = db.relationship("User", foreign_keys=[validated_by])

    @property
    def locked(self):
        return self.status != "draft"


class PayRunAdjustment(db.Model):
    """One change to one employee's pay for the month, with its reason:

        plus   -- added to the gross: a bonus, overtime, a raise paid late
        minus  -- taken off the gross: days of absence
        net    -- taken off the net after the taxes: anything else owed

    A gross change follows the law as said (taxable, CNSS due) like any pay.
    """
    __tablename__ = "pay_run_adjustments"

    KINDS = ("plus", "minus", "net")

    id         = db.Column(db.Integer, primary_key=True)
    run_id     = db.Column(db.Integer, db.ForeignKey("pay_runs.id"), nullable=False, index=True)
    staff_id   = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=False, index=True)
    kind       = db.Column(db.String(6), nullable=False)
    label      = db.Column(db.String(120), nullable=False)
    amount     = db.Column(db.Numeric(18, 2), nullable=False)       # GNF, always positive
    taxable    = db.Column(db.Boolean, nullable=False, default=True)
    cnss       = db.Column(db.Boolean, nullable=False, default=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    run    = db.relationship("PayRun", back_populates="adjustments")
    person = db.relationship("Staff")


class PayRunLine(db.Model):
    """One employee's pay for a validated month, frozen.

    The figures the list and the documents add up sit in columns; the whole
    payslip -- every line, the rates of the time, who he was then -- sits in
    `slip` as JSON, so it prints the same in ten years whatever changed since.
    """
    __tablename__ = "pay_run_lines"
    __table_args__ = (
        db.UniqueConstraint("run_id", "staff_id", name="uq_pay_run_line"),
    )

    id           = db.Column(db.Integer, primary_key=True)
    run_id       = db.Column(db.Integer, db.ForeignKey("pay_runs.id"), nullable=False, index=True)
    staff_id     = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=False, index=True)
    declared     = db.Column(db.Boolean, nullable=False, default=False)
    pay_method   = db.Column(db.String(12))
    gross        = db.Column(db.Integer, nullable=False)
    cnss_employee = db.Column(db.Integer, nullable=False, default=0)
    cnss_employer = db.Column(db.Integer, nullable=False, default=0)
    rts          = db.Column(db.Integer, nullable=False, default=0)
    vf           = db.Column(db.Integer, nullable=False, default=0)
    ta           = db.Column(db.Integer, nullable=False, default=0)
    advances     = db.Column(db.Integer, nullable=False, default=0)    # advances taken back
    prepaid      = db.Column(db.Integer, nullable=False, default=0)    # bonuses the box already paid
    other        = db.Column(db.Integer, nullable=False, default=0)    # adjustments off the net
    net          = db.Column(db.Integer, nullable=False)
    cost         = db.Column(db.Integer, nullable=False)                # gross + employer's charges
    slip         = db.Column(db.Text, nullable=False)                   # JSON, see payroll.compute

    run    = db.relationship("PayRun", back_populates="lines")
    person = db.relationship("Staff")


class VehicleDocument(db.Model):
    """A paper kept on a machine's file: carte grise, assurance, visite
    technique. The name is the one given when it was added."""
    __tablename__ = "vehicle_documents"

    id           = db.Column(db.Integer, primary_key=True)
    vehicle_id   = db.Column(db.Integer, db.ForeignKey("vehicles.id"), nullable=False, index=True)
    name         = db.Column(db.String(160), nullable=False)
    file_key     = db.Column(db.String(200), nullable=False)   # S3 key
    content_type = db.Column(db.String(60))
    created_by   = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    vehicle = db.relationship("Vehicle", back_populates="documents")
    author  = db.relationship("User")


class StaffDocument(db.Model):
    """A scanned paper on a person's file: ID card, licence, diploma."""
    __tablename__ = "staff_documents"

    id           = db.Column(db.Integer, primary_key=True)
    staff_id     = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=False, index=True)
    name         = db.Column(db.String(160), nullable=False)   # the file name as uploaded
    file_key     = db.Column(db.String(200), nullable=False)   # S3 key
    content_type = db.Column(db.String(60))
    created_by   = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    person = db.relationship("Staff", back_populates="documents")


class PersonMatchDismissed(db.Model):
    """"These two are different people", said once on the merge screen so the
    pair is not offered again. Either two people (staff_a < staff_b) or a
    person and a login (staff_a + user_id)."""
    __tablename__ = "person_match_dismissed"

    id         = db.Column(db.Integer, primary_key=True)
    staff_a_id = db.Column(db.Integer, db.ForeignKey("staff.id", ondelete="CASCADE"), nullable=False)
    staff_b_id = db.Column(db.Integer, db.ForeignKey("staff.id", ondelete="CASCADE"), nullable=True)
    user_id    = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class DriverLink:
    """The driver on a record: a link to the person's file (driver_id) and the
    name as it was chosen at the time (operator_text, the "operator" column).

    `operator` reads the person's current name when the link exists -- so a
    renamed driver keeps his history under his new name -- and the old text
    otherwise (a name that matches no file). Setting it writes the text, for
    the forms and approval payloads that still pass a name.

    Queries go through driver_id, or operator_text for an unlinked name.
    """

    @property
    def operator(self):
        if self.driver_id is not None and self.driver is not None:
            return self.driver.name
        return self.operator_text

    @operator.setter
    def operator(self, value):
        self.operator_text = value

    @declared_attr
    def driver(cls):
        return db.relationship("Staff", foreign_keys=[cls.driver_id])


class DriverNameIgnored(db.Model):
    """A driver name on old records that matches no file, left as it is on
    the merge screen so it is not offered again."""
    __tablename__ = "driver_names_ignored"

    id         = db.Column(db.Integer, primary_key=True)
    name       = db.Column(db.String(120), nullable=False, unique=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


# ── Daily operations ──────────────────────────────────────────────────────────


class DailyEntry(DriverLink, db.Model):
    """One operational period for a vehicle (trip, shift, hour block).

    Multiple rows per (vehicle, date) are allowed — a bus running 4 trips
    with 2 drivers means 4 separate rows. The cumulative columns are
    auto-maintained snapshots used by the maintenance rule engine to
    avoid re-summing on every alert evaluation.
    """
    __tablename__ = "daily_entries"

    id               = db.Column(db.Integer, primary_key=True)
    vehicle_id       = db.Column(db.Integer, db.ForeignKey("vehicles.id"), nullable=False)
    date             = db.Column(db.String(10), nullable=False)              # YYYY-MM-DD
    # Fuel is NOT logged here — it is captured as an Expense (category 'fuel').
    trips            = db.Column(db.Integer, nullable=True)                  # for trip-tracked vehicles
    hours            = db.Column(db.Float,   nullable=True)                  # worked hours (direct, or index_end - index_start)
    # Hour-meter index readings for "hours_index" categories; hours = end - start.
    index_start      = db.Column(db.Float,   nullable=True)
    index_end        = db.Column(db.Float,   nullable=True)
    kilometers       = db.Column(db.Float,   nullable=True)
    # Running totals as of this entry — for the maintenance rule engine.
    cumulative_km    = db.Column(db.Float,   nullable=True)
    cumulative_hours = db.Column(db.Float,   nullable=True)
    # The driver: a link to his file, and the name as it was chosen then,
    # kept as a trace (see DriverLink).
    operator_text = db.Column("operator", db.String(120), nullable=True)
    driver_id     = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=True, index=True)
    # A half worked day: the machine served the morning or the afternoon
    # only. A monthly-priced machine bills such a day at half its day price.
    half_day         = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    note             = db.Column(db.String(255), nullable=True)
    photo_key        = db.Column(db.String(200), nullable=True)              # S3 slip photo
    created_by       = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at       = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    vehicle = db.relationship("Vehicle")


# ── Maintenance — rules, records, alerts ──────────────────────────────────────


class MaintenanceRule(db.Model):
    """Trigger definition for proactive maintenance and anomaly alerts."""
    __tablename__ = "maintenance_rules"

    id              = db.Column(db.Integer, primary_key=True)
    name            = db.Column(db.String(120), nullable=False)
    description     = db.Column(db.String(255), nullable=True)
    type            = db.Column(db.String(20),  nullable=False)              # km_recurring | hours_recurring | time_recurring | anomaly
    service_type    = db.Column(db.String(40),  nullable=True)               # which service this schedules: oil_change | filter | … (RECORD_TYPES)
    interval        = db.Column(db.Integer,     nullable=True)               # km, hours, or days
    advance_warning = db.Column(db.Integer,     nullable=True)               # fire N units before threshold

    # Targeting — populate exactly one, or set all_vehicles=True
    vehicle_id   = db.Column(db.Integer, db.ForeignKey("vehicles.id"),            nullable=True)
    category_id  = db.Column(db.Integer, db.ForeignKey("vehicle_categories.id"), nullable=True)
    fleet_id     = db.Column(db.Integer, db.ForeignKey("fleets.id"),             nullable=True)
    all_vehicles = db.Column(db.Boolean, nullable=False, default=False)

    # Anomaly type only
    anomaly_kind   = db.Column(db.String(50),  nullable=True)
    anomaly_params = db.Column(db.JSON,        nullable=True)

    severity         = db.Column(db.String(20),  nullable=False, default="warning")
    notify_in_app    = db.Column(db.Boolean,     nullable=False, default=True)
    notify_email     = db.Column(db.Boolean,     nullable=False, default=False)
    notify_whatsapp  = db.Column(db.Boolean,     nullable=False, default=False)
    is_active        = db.Column(db.Boolean,     nullable=False, default=True)
    created_by       = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at       = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    # The fleet a rule is scoped to, read by its edit form.
    fleet = db.relationship("Fleet")


class ServiceType(db.Model):
    """A kind of service -- vidange, filtres, pneus, réparation -- kept by
    whoever keeps the maintenance rules, the way the store keeps its
    units. A record and a rule store the code; every screen prints the
    name. The eight the app started with are seeded; the rest is theirs
    to add. A type in use is archived, never deleted."""
    __tablename__ = "service_types"

    id         = db.Column(db.Integer,    primary_key=True)
    code       = db.Column(db.String(40), nullable=False, unique=True)
    name       = db.Column(db.String(60), nullable=False, unique=True)
    sort_order = db.Column(db.Integer,    nullable=False, default=0)
    is_active  = db.Column(db.Boolean,    nullable=False, default=True)
    created_at = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)


class ServicePartPurchase(db.Model):
    """A part a service needed that the store did not have, bought outside:
    what, how many, from whom, for how much. Written by whoever records the
    service; it is a request to the cash box until the cashier settles it,
    which writes the expense (on the machine, linked back here) and moves
    the money. Refused, it stays on the service as such. The store is never
    touched: the part went straight onto the machine."""
    __tablename__ = "service_part_purchases"

    id           = db.Column(db.Integer,     primary_key=True)
    record_id    = db.Column(db.Integer,     db.ForeignKey("maintenance_records.id"), nullable=False, index=True)
    service_type = db.Column(db.String(40))                    # which of the record's services it was for
    description  = db.Column(db.String(160), nullable=False)
    quantity     = db.Column(db.Float,       nullable=False, default=1)
    supplier     = db.Column(db.String(120))                   # in words: the seller
    amount       = db.Column(db.Numeric(18, 2),     nullable=False)   # GNF, paid or to pay
    state        = db.Column(db.String(12),  nullable=False, default="pending", index=True)  # pending | settled | refused
    expense_id   = db.Column(db.Integer,     db.ForeignKey("expenses.id"), nullable=True, unique=True)
    refused_note = db.Column(db.String(255))
    requested_by = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at   = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)
    settled_at   = db.Column(db.DateTime)

    record  = db.relationship("MaintenanceRecord", back_populates="purchases")
    # The expense the cashier wrote when she settled it; from the expense's
    # side, the purchase it paid for.
    expense = db.relationship("Expense", foreign_keys=[expense_id],
                              backref=db.backref("part_purchase", uselist=False))
    requester = db.relationship("User", foreign_keys=[requested_by])


class MaintenanceRecord(DriverLink, db.Model):
    """A maintenance event that actually happened — closes the relevant alert
    and resets that rule's counter for the vehicle.

    rule_id is nullable so admins can log ad-hoc maintenance that wasn't
    triggered by a rule. cost is duplicated on Expense when an expense
    is auto-linked — the canonical money record is the Expense; this
    column is convenience for the rule-engine math.
    """
    __tablename__ = "maintenance_records"

    id            = db.Column(db.Integer, primary_key=True)
    vehicle_id    = db.Column(db.Integer, db.ForeignKey("vehicles.id"),          nullable=False)
    rule_id       = db.Column(db.Integer, db.ForeignKey("maintenance_rules.id"), nullable=True)
    type          = db.Column(db.String(40),  nullable=False)                    # the first of `services`, a ServiceType code
    date          = db.Column(db.String(10),  nullable=False)
    kilometers_at = db.Column(db.Float,       nullable=True)
    hours_at      = db.Column(db.Float,       nullable=True)
    # The driver: a link to his file, and the name as it was chosen then,
    # kept as a trace (see DriverLink).
    operator_text = db.Column("operator", db.String(120), nullable=True)
    driver_id     = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=True, index=True)
    supplier      = db.Column(db.String(120), nullable=True)
    description   = db.Column(db.String(255), nullable=True)
    photo_key     = db.Column(db.String(200), nullable=True)
    recorded_by   = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    recorded_at   = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    vehicle = db.relationship("Vehicle")
    rule    = db.relationship("MaintenanceRule")
    # The kinds of service done in this one visit -- vidange, filtres... --
    # each resetting its own rules. `type` keeps the first.
    services = db.relationship("MaintenanceRecordType", back_populates="record",
                               cascade="all, delete-orphan", order_by="MaintenanceRecordType.id")
    # Parts bought outside for this service, each a request to the cash box.
    purchases = db.relationship("ServicePartPurchase", back_populates="record",
                                cascade="all, delete-orphan", order_by="ServicePartPurchase.id")
    # The service's cost lives in the money ledger, not here — one row per
    # record, created/updated/removed alongside it by the maintenance blueprint.
    expense = db.relationship(
        "Expense", uselist=False,
        primaryjoin="Expense.maintenance_record_id == MaintenanceRecord.id",
        foreign_keys="Expense.maintenance_record_id",
        cascade="all, delete-orphan",
    )
    # Parts taken from the store for this service. Deleting the record deletes
    # these movements, which puts the parts back in stock on its own.
    part_movements = db.relationship(
        "StockMovement", back_populates="record",
        foreign_keys="StockMovement.maintenance_record_id",
        cascade="all, delete-orphan",
    )

    @property
    def cost(self):
        """Read-through to the linked expense, so templates keep using `.cost`.
        Labour and outside work only — parts are valued from the store."""
        return self.expense.amount if self.expense else None

    @property
    def parts_value(self):
        """What the parts taken for this service were worth, at the value frozen
        when they left the store. Returns are netted off. Not money in the
        ledger: the parts were paid for when they were bought."""
        return sum(m.value or 0 for m in self.part_movements
                   if m.kind == "sortie") - \
               sum(m.value or 0 for m in self.part_movements
                   if m.kind == "retour")

    @property
    def total_cost(self):
        """Labour (ledger) + parts (store) — what the service really cost."""
        return (self.cost or 0) + self.parts_value

    @property
    def types(self):
        """The codes of the services done, in the order they were ticked."""
        return [s.type for s in self.services] or [self.type]

    def set_types(self, codes):
        """Replace the services done with `codes`; `type` follows the first."""
        keep = {s.type: s for s in self.services}
        self.services = [keep.get(c) or MaintenanceRecordType(type=c) for c in codes]
        self.type = codes[0]

    def parts_value_for(self, code):
        """What the store parts taken for one of its services were worth."""
        first = self.types[0]
        mine = [m for m in self.part_movements if (m.service_type or first) == code]
        return (sum(m.value or 0 for m in mine if m.kind == "sortie")
                - sum(m.value or 0 for m in mine if m.kind == "retour"))


class MaintenanceRecordType(db.Model):
    """One kind of service done in a maintenance visit."""
    __tablename__ = "maintenance_record_types"
    __table_args__ = (db.UniqueConstraint("record_id", "type"),)

    id        = db.Column(db.Integer,    primary_key=True)
    record_id = db.Column(db.Integer,    db.ForeignKey("maintenance_records.id"), nullable=False, index=True)
    type      = db.Column(db.String(40), nullable=False, index=True)   # a ServiceType code

    record = db.relationship("MaintenanceRecord", back_populates="services")


class Alert(db.Model):
    __tablename__ = "alerts"

    id            = db.Column(db.Integer, primary_key=True)
    rule_id       = db.Column(db.Integer, db.ForeignKey("maintenance_rules.id"), nullable=False)
    vehicle_id    = db.Column(db.Integer, db.ForeignKey("vehicles.id"),          nullable=False)
    triggered_at  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    severity      = db.Column(db.String(20),  nullable=False)
    message       = db.Column(db.String(255), nullable=False)

    status                       = db.Column(db.String(20), nullable=False, default="open")  # open | snoozed | resolved | dismissed
    snoozed_until                = db.Column(db.DateTime, nullable=True)
    resolved_at                  = db.Column(db.DateTime, nullable=True)
    resolved_by                  = db.Column(db.Integer,  db.ForeignKey("users.id"), nullable=True)
    resolution_note              = db.Column(db.String(255), nullable=True)
    resolution_maintenance_id    = db.Column(db.Integer,  db.ForeignKey("maintenance_records.id"), nullable=True)

    vehicle = db.relationship("Vehicle")
    rule    = db.relationship("MaintenanceRule")


# ── Expenses ──────────────────────────────────────────────────────────────────


class Expense(DriverLink, db.Model):
    """THE single money ledger — every cost lands here, whatever the screen it
    was entered from:

      • Carburant page   → category "fuel"      (always tied to a vehicle)
      • Dépenses page    → accident / lavage / autre, tied to a vehicle or not
      • Fiche d'entretien → category "entretien", created automatically and
        linked back through maintenance_record_id (a service's cost lives here,
        never on MaintenanceRecord, so nothing is ever counted twice)
      • Entrée en stock  → category "pieces", linked through stock_movement_id.
        Buying parts is the only moment parts cost money: issuing one to a
        vehicle later adds NO row here, it only attributes this one.

    Scope rules: fleet_id set = a client's cost, visible to that fleet's users;
    fleet_id null = a company cost, visible to anyone who may see expenses.
    A cost with no vehicle must carry a `label` naming it.
    """
    __tablename__ = "expenses"

    id                    = db.Column(db.Integer, primary_key=True)
    vehicle_id            = db.Column(db.Integer, db.ForeignKey("vehicles.id"), nullable=True)  # null = not tied to a vehicle
    fleet_id              = db.Column(db.Integer, db.ForeignKey("fleets.id"),   nullable=True)  # null = company-wide cost (no client)
    label                 = db.Column(db.String(120), nullable=True)                              # name of the cost — required when there is no vehicle
    category              = db.Column(db.String(40), nullable=False)                              # fuel | accident | lavage | autre | entretien (system)
    date                  = db.Column(db.String(10), nullable=False)
    amount                = db.Column(db.Numeric(18, 2),    nullable=False)                              # GNF
    liters                = db.Column(db.Float,      nullable=True)                               # for fuel category
    # How many of whatever was bought, when the voucher says so ("5 ampoules").
    # A note on the cost, nothing more: it moves no stock and joins to nothing.
    quantity              = db.Column(db.Float,      nullable=True)
    currency              = db.Column(db.String(5),  nullable=False, default="GNF")
    payment_method        = db.Column(db.String(20),  nullable=True)                              # mobile_money | cash | transfer | cheque | other
    payment_reference     = db.Column(db.String(60),  nullable=True)                              # cheque no., transfer ref., transaction id…
    # The driver: a link to his file, and the name as it was chosen then,
    # kept as a trace (see DriverLink).
    operator_text = db.Column("operator", db.String(120), nullable=True)
    driver_id     = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=True, index=True)
    supplier              = db.Column(db.String(120), nullable=True)
    description           = db.Column(db.String(255), nullable=True)
    photo_key             = db.Column(db.String(200), nullable=True)                              # S3 receipt

    # Cross-link when an expense IS a maintenance event (auto-closes the alert)
    maintenance_record_id = db.Column(db.Integer, db.ForeignKey("maintenance_records.id"), nullable=True)
    # … or when it IS a stock entry (parts bought for the store)
    stock_movement_id     = db.Column(db.Integer, db.ForeignKey("stock_movements.id"), nullable=True)
    # Where the money was spent. Optional, and what tells a field cost from an
    # office one: with a site it is terrain, without it société.
    site_id               = db.Column(db.Integer, db.ForeignKey("sites.id"), nullable=True)
    # Who the money went out for: an advance, a mission, a phone bill. A real
    # link, unlike the `operator` name above it, so one person is one row and
    # not three spellings.
    staff_id              = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=True)
    # Which purse the money came out of. Empty is the ordinary case: the cash in
    # the box. Naming an account says the box never held this money -- someone
    # advanced it -- and the matching money-in is written alongside so the box's
    # balance ends where it started. See sync_account_movement().
    account_id            = db.Column(db.Integer, db.ForeignKey("cash_accounts.id"), nullable=True)
    # The account this cost is coded to on the plan, for the journal. Empty
    # until someone picks it; a code the store or a service wrote is empty too.
    ledger_code           = db.Column(db.String(12), nullable=True, index=True)

    created_by = db.Column(db.Integer,  db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    vehicle = db.relationship("Vehicle")
    fleet   = db.relationship("Fleet")
    site    = db.relationship("Site")
    account = db.relationship("CashAccount")
    staff   = db.relationship("Staff", foreign_keys=[staff_id])
    # The instalment this cost settles, when it was paid against a supplier's
    # bill. Like the money-in below it, it belongs to the cost: written,
    # corrected and deleted with it, never on its own.
    supplier_payment = db.relationship(
        "SupplierPayment", uselist=False,
        primaryjoin="SupplierPayment.expense_id == Expense.id",
        foreign_keys="SupplierPayment.expense_id",
        back_populates="expense",
        cascade="all, delete-orphan",
    )
    # The money-in that pairs with this cost when an account paid it. It belongs
    # to the cost: written, corrected and deleted with it, never on its own.
    cash_movement = db.relationship(
        "CashMovement", uselist=False,
        primaryjoin="CashMovement.expense_id == Expense.id",
        foreign_keys="CashMovement.expense_id",
        back_populates="expense",
        cascade="all, delete-orphan",
    )
    # A cost for several machines at once: vehicle_id stays empty and each
    # machine carries its share here. One machine is vehicle_id, as ever.
    shares = db.relationship("ExpenseShare", back_populates="expense",
                             cascade="all, delete-orphan", order_by="ExpenseShare.id")

    @property
    def machines(self):
        """The machines the cost is for: its one, or those it is split over."""
        if self.vehicle:
            return [self.vehicle]
        return [s.vehicle for s in self.shares]

    def share_for(self, vehicle_id):
        """What this cost puts on one machine: all of it, or its share."""
        if self.vehicle_id == vehicle_id:
            return self.amount
        return sum(s.amount for s in self.shares if s.vehicle_id == vehicle_id)


class ExpenseShare(db.Model):
    """One machine's part of a cost split over several. The parts add up to
    the cost, split evenly; the cost itself stays one line in the cash box."""
    __tablename__ = "expense_shares"

    id         = db.Column(db.Integer, primary_key=True)
    expense_id = db.Column(db.Integer, db.ForeignKey("expenses.id", ondelete="CASCADE"), nullable=False, index=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey("vehicles.id"), nullable=False, index=True)
    amount     = db.Column(db.Numeric(18, 2), nullable=False)   # GNF

    expense = db.relationship("Expense", back_populates="shares")
    vehicle = db.relationship("Vehicle")


class Site(db.Model):
    """A place the company spends money: Siguiri, Mandiana, the yard.

    A short list the cashier keeps herself, so "all of Siguiri's costs in March"
    is a filter rather than a search through free text where one person wrote
    Siguiri and the next wrote siguiri.
    """
    __tablename__ = "sites"

    id         = db.Column(db.Integer,     primary_key=True)
    name       = db.Column(db.String(80),  nullable=False, unique=True)
    sort_order = db.Column(db.Integer,     nullable=False, default=0)
    is_active  = db.Column(db.Boolean,     nullable=False, default=True)
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)


class CashAccount(db.Model):
    """Where the cash box's money comes from, and where it goes back to.

    The boss's own account, the company's, a mobile-money agent who fronts the
    money when the box runs dry. Money in names the account it came from, money
    out names the one it went to, so each carries a running balance: what the
    box has taken from it, less what it has given back.

    `is_repayable` says how that balance reads. An agent's advance and the
    boss's own money are owed back; what the company puts in is its own. Same
    arithmetic, and without the flag the two would sit in one list looking alike.
    """
    __tablename__ = "cash_accounts"

    id           = db.Column(db.Integer,     primary_key=True)
    name         = db.Column(db.String(80),  nullable=False, unique=True)
    # Free text, not a number: an account here may be a bank account, a mobile
    # money line, or nothing at all -- so it is never checked or added up.
    number       = db.Column(db.String(60))
    is_repayable = db.Column(db.Boolean,     nullable=False, default=False)
    # What a company account is: a bank, where money moves only by transfer
    # or cheque, or a mobile-money line, where it moves only as mobile money.
    # Meaningless on an account that is owed back.
    kind         = db.Column(db.String(10),  nullable=False, default="bank")   # bank | mobile
    # The money the account holds: GNF, or USD for a dollar account. A
    # dollar account only ever pays the dollar bills of suppliers, and its
    # balance is counted in dollars; nothing converts between the two. An
    # account owed back is always in GNF.
    currency     = db.Column(db.String(3),   nullable=False, default="GNF", server_default="GNF")
    # The account of the plan this purse is: 571 for the till, a sub-account
    # of 521 per bank, 462 for the boss's own money (owed back, so a tiers,
    # not treasury). Every movement from the purse takes it as counterpart.
    ledger_code  = db.Column(db.String(12),  index=True)
    # What a company account held on the day the app started following it.
    # Lines dated before that day are already in it, so the balance counts
    # from there. Never set on an account that is owed back: that one has
    # no money of its own, only a debt.
    opening_balance = db.Column(db.Numeric(18, 2))                 # GNF
    opening_date    = db.Column(db.String(10))              # YYYY-MM-DD
    sort_order   = db.Column(db.Integer,     nullable=False, default=0)
    is_active    = db.Column(db.Boolean,     nullable=False, default=True)
    created_at   = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    def methods(self, to_till=False):
        """How money may move on this account. A bank: transfer or cheque --
        and, to fill the cash box, cash drawn at the counter. A mobile-money
        line: mobile money. An account owed back is not the company's, and
        keeps every way. None means no limit."""
        if self.is_repayable:
            return None
        if self.kind == "mobile":
            return ("mobile_money",)
        return ("cheque", "cash") if to_till else ("transfer", "cheque")


class AccountDeposit(db.Model):
    """Money put on one of the company's accounts that is not a client
    paying a bill: the boss adding money, a loan coming in, a refund.
    Recorded by whoever keeps Facturation, on the account's page.

    A client's payment is not one: it is entered on the invoice and lands
    on the account by itself."""
    __tablename__ = "account_deposits"

    id          = db.Column(db.Integer,     primary_key=True)
    account_id  = db.Column(db.Integer,     db.ForeignKey("cash_accounts.id"), nullable=False, index=True)
    date        = db.Column(db.String(10),  nullable=False)   # YYYY-MM-DD
    amount      = db.Column(db.Numeric(18, 2),     nullable=False)   # GNF
    currency    = db.Column(db.String(5),   nullable=False, default="GNF")
    method      = db.Column(db.String(20),  nullable=False)   # transfer | cheque | cash | mobile_money | other
    reference   = db.Column(db.String(60))                    # transfer ref., cheque no.
    source      = db.Column(db.String(120), nullable=False)   # where the money came from, in words
    description = db.Column(db.String(255))
    ledger_code = db.Column(db.String(12),  index=True)       # what it is: capital, a loan, a partner's money
    photo_key   = db.Column(db.String(200))                   # the bank slip, scanned
    created_by  = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at  = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    account = db.relationship("CashAccount")


# ── Caisse (petty cash) ───────────────────────────────────────────────────────


class CashTransfer(db.Model):
    """Money Facturation sends from a company account to the cash box.

    The cash box no longer takes money from the company's accounts on its
    own word. Facturation declares the sending; it leaves the account at
    once, and waits in the box's "À régler" until the cashier counts it and
    confirms the same amount -- only then is it in the box, as a money-in
    tied back here. Or she says it never came, and the sending is cancelled.

        sent      — declared by Facturation, out of the account, not yet in the box
        received  — confirmed by the cashier; the money-in is `movement`
        refused   — the cashier says it did not arrive; out of nowhere, into nowhere
    """
    __tablename__ = "cash_transfers"

    id           = db.Column(db.Integer,     primary_key=True)
    account_id   = db.Column(db.Integer,     db.ForeignKey("cash_accounts.id"), nullable=False, index=True)
    date         = db.Column(db.String(10),  nullable=False)   # YYYY-MM-DD, the day it was sent
    amount       = db.Column(db.Numeric(18, 2),     nullable=False)   # GNF
    method       = db.Column(db.String(20),  nullable=False)   # cash | mobile_money | transfer | cheque
    reference    = db.Column(db.String(60))
    note         = db.Column(db.String(255))
    photo_key    = db.Column(db.String(200))                   # the withdrawal slip, scanned
    status       = db.Column(db.String(12),  nullable=False, default="sent", index=True)
    created_by   = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at   = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)
    received_by  = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    received_at  = db.Column(db.DateTime)
    refused_by   = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    refused_at   = db.Column(db.DateTime)
    refused_note = db.Column(db.String(255))
    # The bank's fee on the withdrawal, written as a bank charge on the same
    # account and kept in step with the sending.
    fee_charge_id = db.Column(db.Integer, db.ForeignKey("bank_charges.id"), nullable=True, unique=True)

    account  = db.relationship("CashAccount")
    fee_charge = db.relationship("BankCharge", foreign_keys=[fee_charge_id])
    sender   = db.relationship("User", foreign_keys=[created_by])
    receiver = db.relationship("User", foreign_keys=[received_by])


class AccountTransfer(db.Model):
    """Money moved from one company account to another: the bank to the
    Orange Money line, one bank to another. Out of the first and into the
    second on the same day; neither a cost nor an income. Never to or from
    an account that is owed back -- that would be a loan or a repayment.
    Money for the cash box goes through CashTransfer, which the cashier
    confirms.

    The bank's fee, when there is one, is a bank charge on the first
    account, written and kept in step from here."""
    __tablename__ = "account_transfers"

    id            = db.Column(db.Integer,     primary_key=True)
    account_id    = db.Column(db.Integer,     db.ForeignKey("cash_accounts.id"), nullable=False, index=True)  # from
    to_account_id = db.Column(db.Integer,     db.ForeignKey("cash_accounts.id"), nullable=False, index=True)
    date          = db.Column(db.String(10),  nullable=False)   # YYYY-MM-DD
    amount        = db.Column(db.Numeric(18, 2),     nullable=False)   # GNF
    method        = db.Column(db.String(20),  nullable=False)   # transfer | cheque | mobile_money | other
    reference     = db.Column(db.String(60))
    note          = db.Column(db.String(255))
    photo_key     = db.Column(db.String(200))                   # the transfer order, scanned
    fee_charge_id = db.Column(db.Integer,     db.ForeignKey("bank_charges.id"), nullable=True, unique=True)
    created_by    = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at    = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    account    = db.relationship("CashAccount", foreign_keys=[account_id])
    to_account = db.relationship("CashAccount", foreign_keys=[to_account_id])
    fee_charge = db.relationship("BankCharge", foreign_keys=[fee_charge_id])


class CashMovement(db.Model):
    """Money moving between the cash box and an account, or lent to staff.

        depot   — money paid in, from an account (+)
        retrait — money taken back out to one (−)
        avance  — an advance on salary handed to an employee (−), taken back
                  in full from the salary of `advance_month`
        prime   — a bonus the box pays an employee (−): it goes on the payslip
                  of `advance_month` as pay, already paid
        salaire — the net pay of `advance_month` handed to an employee paid by
                  Orange Money or in cash (−), once that month is validated

    A withdrawal is not a cost: the boss taking his own money back spends
    nothing on the company's behalf, and filing it as an expense would inflate
    every cost total by his personal spending. The costs themselves stay in the
    ledger, so the balance is deposits, less withdrawals, less those costs.
    """
    __tablename__ = "cash_movements"

    id         = db.Column(db.Integer,     primary_key=True)
    kind       = db.Column(db.String(20),  nullable=False, default="depot")  # depot | retrait | avance | prime | salaire
    date       = db.Column(db.String(10),  nullable=False)              # YYYY-MM-DD
    amount     = db.Column(db.Numeric(18, 2),     nullable=False)              # GNF
    currency   = db.Column(db.String(5),   nullable=False, default="GNF")
    account_id = db.Column(db.Integer,     db.ForeignKey("cash_accounts.id"), nullable=True)
    source     = db.Column(db.String(120), nullable=True)   # free-text note, kept from before
    method     = db.Column(db.String(20),  nullable=True)   # cash | mobile_money
    reference  = db.Column(db.String(60),  nullable=True)
    note       = db.Column(db.String(255), nullable=True)
    # Set when this money-in was written for a cost an account paid directly.
    # Such a line is not the cashier's to edit: it mirrors the cost.
    expense_id = db.Column(db.Integer,     db.ForeignKey("expenses.id"), nullable=True, unique=True)
    # Set when this money-in is the cash box confirming money Facturation
    # sent from a company account. Like the line above, it mirrors the
    # sending and is not the cashier's to edit.
    transfer_id = db.Column(db.Integer,    db.ForeignKey("cash_transfers.id"), nullable=True, unique=True)
    # An advance: who got it, and the month whose salary pays it back. Lent,
    # not spent -- like a withdrawal it is no cost of the company's.
    staff_id      = db.Column(db.Integer,  db.ForeignKey("staff.id"), nullable=True, index=True)
    advance_month = db.Column(db.String(7))     # YYYY-MM
    # A bonus: which kind (a PayAllowance of kind "bonus").
    pay_item_id   = db.Column(db.Integer,  db.ForeignKey("pay_allowances.id"), nullable=True)
    created_by = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    account = db.relationship("CashAccount")
    staff   = db.relationship("Staff")
    pay_item = db.relationship("PayAllowance")
    expense = db.relationship("Expense", back_populates="cash_movement",
                              foreign_keys=[expense_id])


# ── Factures fournisseurs (invoices the company owes) ─────────────────


class Supplier(db.Model):
    """Someone who sends the company a bill: a garage, a parts shop, a landlord.

    Kept as a short list rather than free text for the same reason sites are:
    so "everything we owe Garage Diallo" is a filter and not a search through
    six spellings of the same name.
    """
    __tablename__ = "suppliers"

    id         = db.Column(db.Integer,     primary_key=True)
    name       = db.Column(db.String(80),  nullable=False, unique=True)
    # permanent: the garages and lessors worked with all year. divers: the
    # supplier of a day. The code says which at a glance -- FP-003 or FD-017 --
    # and is issued by the app when the supplier is created, never typed. A
    # supplier that changes kind is issued a code in its new series; only the
    # current code is ever shown.
    kind       = db.Column(db.String(10),  nullable=False, default="divers")
    code       = db.Column(db.String(12),  nullable=False, unique=True)
    contact    = db.Column(db.String(80))                   # phone, or whoever answers
    email      = db.Column(db.String(120))                  # printed on a bon de commande
    address    = db.Column(db.String(200))
    note       = db.Column(db.String(255))
    # Leases machines to the company and bills their hours and trips -- the
    # ones the daily entries record. Stored, not derived from having machines:
    # a lessor with none attached yet is still a lessor.
    provides_machines = db.Column(db.Boolean, nullable=False, default=False)
    # Sells parts to the store: the ones a bon de commande can be addressed
    # to. Independent of the above, so a supplier can be one, the other or
    # both. On by default: a supplier written down from the store is a parts
    # supplier by definition, and the bills page starts its box ticked.
    provides_parts = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    # The supplier's account on the plan, under 4011: a permanent supplier
    # gets his own, numbered after his FP code (FP-003 -> 4011003), created
    # the first time a bill or a payment names him; the occasional ones share
    # one. Every settlement of his bills is coded to it.
    ledger_code = db.Column(db.String(12), index=True)
    # His dollar account, once opened: his dollar bills, their payments and
    # a dollar opening balance, counted apart from the GNF. Its own code on
    # the plan, when the comptable gives it one.
    has_usd         = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    ledger_code_usd = db.Column(db.String(12), nullable=True)

    def code_for(self, currency):
        """His account on the plan for this money: the dollar one for
        dollars when it is set, else the usual one."""
        return (self.ledger_code_usd or self.ledger_code) if currency == "USD" else self.ledger_code
    sort_order = db.Column(db.Integer,     nullable=False, default=0)
    is_active  = db.Column(db.Boolean,     nullable=False, default=True)
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    machines = db.relationship("Vehicle", back_populates="supplier",
                               order_by="Vehicle.code")

    @property
    def live_machines(self):
        """Its machines that still exist: a deleted one keeps the link for its
        history but is nobody's to count."""
        return [v for v in self.machines if v.deleted_at is None]


SUPPLIER_CODE_PREFIX = {"permanent": "FP", "divers": "FD"}


@db.event.listens_for(Supplier, "before_insert")
def _supplier_code_on_insert(mapper, connection, target):
    """A supplier written without a code -- by a seed, a script, a test --
    still gets one, in its kind's series, so the NOT NULL never bites and the
    numbering never has a gap. The form issues its own the same way; this is
    the net under every other path."""
    if target.code:
        return
    prefix = SUPPLIER_CODE_PREFIX.get(target.kind or "divers", "FD") + "-"
    rows = connection.execute(
        db.select(Supplier.__table__.c.code)
        .where(Supplier.__table__.c.code.like(prefix + "%"))).fetchall()
    highest = 0
    for (code,) in rows:
        try:
            highest = max(highest, int(code[len(prefix):]))
        except (TypeError, ValueError):
            pass
    target.code = "%s%03d" % (prefix, highest + 1)


# Which machines a supplier bill concerns: none, one, or several. A link to
# read the bill from the machine's page, not a share of its cost.
supplier_invoice_vehicles = db.Table(
    "supplier_invoice_vehicles",
    db.Column("invoice_id", db.Integer, db.ForeignKey("supplier_invoices.id", ondelete="CASCADE"), primary_key=True),
    db.Column("vehicle_id", db.Integer, db.ForeignKey("vehicles.id", ondelete="CASCADE"), primary_key=True, index=True),
)


class SupplierInvoice(db.Model):
    """A bill the company has received and owes — the other direction from the
    facturation screen, which bills clients.

    This is a register, not a till: nothing here touches the cash box or the
    expense ledger. The money leaving is logged as an expense like any other,
    and an invoice recorded here as well would be the same money counted twice.
    What it answers is "what do we owe, and to whom".

    A bill is settled in instalments: the cash box pays part of it in cash
    this week, accounting wires the rest next month. Each of those is a
    SupplierPayment of its own, with its own date and its own method, so the
    history reads as it happened instead of collapsing into one figure.

    Nothing about the payment is stored here that can be worked out: what is
    paid is the sum of those rows, and paid / part-paid / untouched follows
    from it, so no stored figure can drift away from the instalments.
    """
    __tablename__ = "supplier_invoices"

    id          = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=False)
    number      = db.Column(db.String(60))                  # the supplier's own reference
    date        = db.Column(db.String(10), nullable=False)  # YYYY-MM-DD, the invoice's date
    # What the company already owed this supplier when the app started, from
    # the old books: one per supplier. Paid like any bill and counted in what
    # is owed, but not a purchase of the period.
    is_opening  = db.Column(db.Boolean,    nullable=False, default=False)
    # The day the paper actually reached the company, which is rarely the day
    # the supplier wrote on it. It is the one that says whether a bill has been
    # sitting on someone's desk, so it is asked for separately.
    received_on = db.Column(db.String(10))
    due_date    = db.Column(db.String(10))                  # when it falls due, if it says
    amount      = db.Column(db.Numeric(18, 2), nullable=False)  # GNF, cents allowed
    currency    = db.Column(db.String(5),  nullable=False, default="GNF")
    description = db.Column(db.String(255))
    photo_key   = db.Column(db.String(200))                 # S3 photo of the paper
    ledger_code = db.Column(db.String(12), index=True)      # the account it is coded to, for the journal
    # The machines the bill is about, if any (see supplier_invoice_vehicles):
    # a link only, for now -- the bill is not counted as any machine's cost.
    # The purchase order this bill settles, when it came from one: what was
    # ordered, received and billed can then be read side by side.
    purchase_order_id = db.Column(db.Integer, db.ForeignKey("purchase_orders.id"), nullable=True, index=True)

    created_by = db.Column(db.Integer,  db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    supplier = db.relationship("Supplier")
    vehicles = db.relationship("Vehicle", secondary="supplier_invoice_vehicles",
                               order_by="Vehicle.code",
                               backref=db.backref("supplier_invoices", lazy="dynamic"))
    purchase_order = db.relationship("PurchaseOrder", backref=db.backref("invoices", order_by="SupplierInvoice.date"))
    payments = db.relationship(
        "SupplierPayment", back_populates="invoice",
        order_by="SupplierPayment.date",
        cascade="all, delete-orphan")

    @property
    def paid_amount(self):
        """The instalments added up, never counting past the bill itself: an
        overpayment keyed in by mistake must not make other bills read as
        owing less than they do."""
        return min(sum(p.amount or 0 for p in self.payments), self.amount or 0)

    @property
    def remaining(self):
        """What is still owed on it."""
        return max((self.amount or 0) - self.paid_amount, 0)

    @property
    def status(self):
        """paid | partial | unpaid — read off the instalments, never stored."""
        if self.remaining <= 0:
            return "paid"
        return "partial" if self.payments else "unpaid"

    def is_overdue(self, today=None):
        """Past its due date with money still on it. Dates are YYYY-MM-DD
        strings, so comparing them as text is comparing them as dates."""
        if not self.due_date or self.remaining <= 0:
            return False
        return self.due_date < (today or date.today().isoformat())


class BankCharge(db.Model):
    """A charge paid straight from a bank account, by transfer or cheque,
    with no supplier bill behind it: a donation wired to an association,
    bank fees, a salary paid by transfer. Recorded on the Banque page by the
    person who keeps the bank, next to the bills. Never the cash box's
    money: the box's own spending is an Expense.

    Coded to the account of what the money was for, since no other line
    carries the charge."""
    __tablename__ = "bank_charges"

    id          = db.Column(db.Integer,     primary_key=True)
    account_id  = db.Column(db.Integer,     db.ForeignKey("cash_accounts.id"), nullable=False, index=True)
    date        = db.Column(db.String(10),  nullable=False)   # YYYY-MM-DD
    amount      = db.Column(db.Numeric(18, 2),     nullable=False)   # GNF
    currency    = db.Column(db.String(5),   nullable=False, default="GNF")
    method      = db.Column(db.String(20),  nullable=False)   # transfer | cheque | other
    reference   = db.Column(db.String(60))                    # cheque no., transfer ref.
    payee       = db.Column(db.String(120), nullable=False)   # who was paid, in words
    description = db.Column(db.String(255))                   # what for
    ledger_code = db.Column(db.String(12),  index=True)       # the account it is coded to
    photo_key   = db.Column(db.String(200))                   # the transfer order or cheque stub, scanned
    created_by  = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at  = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    account = db.relationship("CashAccount")


class SupplierPayment(db.Model):
    """One instalment against a supplier's bill.

    Where the money came from decides where it is entered, and the two never
    overlap:

      • the cash box paid it — then it is entered on the Dépenses page like any
        other cost, and the cost writes this row beside itself. It belongs to
        that cost: corrected and deleted with it, never on its own, so the
        money that left the box is described in exactly one place.

      • anyone else paid it — accounting wiring the balance, say. Those people
        have no business in the cash box and no access to it, so they enter the
        instalment on the invoice itself and `expense_id` stays empty. Nothing
        touches the box, because nothing left it.

    That split is what keeps a payment from being counted twice: a row with an
    expense is the cash box's and cannot be edited from the invoice; a row
    without one never reaches the cash box at all.
    """
    __tablename__ = "supplier_payments"

    id         = db.Column(db.Integer,     primary_key=True)
    invoice_id = db.Column(db.Integer,     db.ForeignKey("supplier_invoices.id"),
                           nullable=False)
    date       = db.Column(db.String(10),  nullable=False)   # YYYY-MM-DD
    amount     = db.Column(db.Numeric(18, 2), nullable=False)  # GNF, cents allowed
    method     = db.Column(db.String(20))                    # cash | mobile_money | transfer | cheque
    reference  = db.Column(db.String(60))                    # cheque no., transfer ref…
    # The paying-in slip or the cheque, scanned. A payment settling several
    # bills at once carries the same document on each of its lines.
    photo_key  = db.Column(db.String(200))
    # Where the money came from, when it is known: the company's bank account,
    # the Orange Money line, the boss's own. A label -- it moves no balance.
    # On the cash box's instalments it mirrors the cost's "Payé par".
    account_id = db.Column(db.Integer,     db.ForeignKey("cash_accounts.id"), nullable=True)
    # Several bills of one supplier settled by a single transfer: each gets
    # its own instalment, and they share this mark so the account shows the
    # one line the bank statement shows.
    batch      = db.Column(db.String(32),  nullable=True, index=True)
    # Set when the cash box paid: the cost this instalment mirrors.
    expense_id = db.Column(db.Integer,     db.ForeignKey("expenses.id"),
                           nullable=True, unique=True)
    # The supplier's account on the plan at the time, for the journal: the
    # settlement clears the debt, it never carries the bill's charge.
    ledger_code = db.Column(db.String(12),  index=True)

    created_by = db.Column(db.Integer,  db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    invoice = db.relationship("SupplierInvoice", back_populates="payments")
    account = db.relationship("CashAccount")
    expense = db.relationship("Expense", back_populates="supplier_payment",
                              foreign_keys=[expense_id])

    @property
    def from_cash_box(self):
        """True when this instalment is the cash box's, and so is read-only on
        the invoice."""
        return self.expense_id is not None


# ── Clients (who the machines work for) ─────────────────────────────────────


class Client(db.Model):
    """Who the machines work for. The mirror of a lessor supplier: machines
    are placed with a client and each is priced there, in ClientRate. The
    address, NIF and RCCM are for the day a bill has to carry them.

    Codes are CL-001, CL-002... issued by the app when the client is created,
    never typed. A client that was ever priced is archived, not deleted.
    """
    __tablename__ = "clients"

    id         = db.Column(db.Integer,     primary_key=True)
    name       = db.Column(db.String(80),  nullable=False, unique=True)
    code       = db.Column(db.String(12),  nullable=False, unique=True)
    # The client's account on the plan, under 4111, numbered after his code
    # (CL-003 -> 4111003), made when his first invoice is issued. Every
    # invoice is owed on it and every receipt clears it.
    ledger_code = db.Column(db.String(12), index=True)
    # His dollar account, once opened: his dollar bills, their payments and
    # a dollar opening balance, counted apart from the GNF. Its own code on
    # the plan, when the comptable gives it one.
    has_usd         = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    ledger_code_usd = db.Column(db.String(12), nullable=True)

    def code_for(self, currency):
        """His account on the plan for this money: the dollar one for
        dollars when it is set, else the usual one."""
        return (self.ledger_code_usd or self.ledger_code) if currency == "USD" else self.ledger_code
    contact    = db.Column(db.String(80))
    address    = db.Column(db.String(200))
    email      = db.Column(db.String(120))
    po_box     = db.Column(db.String(60))                   # B.P. 1006
    attention  = db.Column(db.String(120))                  # whom its bills are addressed to, by default
    tax_id     = db.Column(db.String(40))                   # NIF
    rccm       = db.Column(db.String(40))
    note       = db.Column(db.String(255))
    sort_order = db.Column(db.Integer,     nullable=False, default=0)
    is_active  = db.Column(db.Boolean,     nullable=False, default=True)
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    machines = db.relationship("Vehicle", back_populates="client", order_by="Vehicle.code")
    rates    = db.relationship("ClientRate", back_populates="client",
                               cascade="all, delete-orphan")

    @property
    def live_machines(self):
        """Its machines that still exist: a deleted one keeps the link for
        its history but is nobody's to count."""
        return [v for v in self.machines if v.deleted_at is None]

    @property
    def has_history(self):
        """True once an invoice was issued to it, cancelled or not: a numbered
        document must keep its client, so from then on it is archived, never
        deleted. Prices alone are not history; they go with the client."""
        return db.session.query(ClientInvoice.id).filter_by(client_id=self.id).first() is not None


class ClientRate(db.Model):
    """Dated price of one machine for one client: GNF per worked unit (trip
    or hour, whichever its category counts). Append-only: a new price is a
    new row with its date of effect, so a past month re-bills at the price
    that applied then. In force on a date = greatest effective_from <= date.
    """
    __tablename__ = "client_rates"

    id             = db.Column(db.Integer,    primary_key=True)
    client_id      = db.Column(db.Integer,    db.ForeignKey("clients.id"),  nullable=False, index=True)
    vehicle_id     = db.Column(db.Integer,    db.ForeignKey("vehicles.id"), nullable=False, index=True)
    rate_per_unit  = db.Column(db.Numeric(18, 2),    nullable=False)              # GNF per trip / hour
    effective_from = db.Column(db.String(10), nullable=False)              # YYYY-MM-DD
    created_at     = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)
    created_by     = db.Column(db.Integer,    db.ForeignKey("users.id"), nullable=True)

    client  = db.relationship("Client", back_populates="rates")
    vehicle = db.relationship("Vehicle")


class SupplierRate(db.Model):
    """Dated price the company pays a lessor for one machine, the cost side
    of ClientRate. A supplier bills either per worked unit (trip or hour,
    whichever the machine's category counts) or a fixed amount per month:
    `basis` is "unit" or "month", and it is dated with the price, so a lessor
    that moves from hourly to monthly keeps its hourly months as they were.
    Append-only: a new price is a new row with its date of effect; the price
    in force on a date is the row with the greatest effective_from <= date.
    """
    __tablename__ = "supplier_rates"

    id             = db.Column(db.Integer,    primary_key=True)
    supplier_id    = db.Column(db.Integer,    db.ForeignKey("suppliers.id"), nullable=False, index=True)
    vehicle_id     = db.Column(db.Integer,    db.ForeignKey("vehicles.id"),  nullable=False, index=True)
    basis          = db.Column(db.String(5),  nullable=False, default="unit")  # unit | month
    rate           = db.Column(db.Numeric(18, 2),    nullable=False)                  # GNF per unit, or per month
    effective_from = db.Column(db.String(10), nullable=False)                  # YYYY-MM-DD
    created_at     = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)
    created_by     = db.Column(db.Integer,    db.ForeignKey("users.id"), nullable=True)

    supplier = db.relationship("Supplier")
    vehicle  = db.relationship("Vehicle")


class SupplierImport(db.Model):
    """An old supplier ledger read from Excel, waiting for its doubtful points
    to be decided before anything is written (see ledger_import.py). `data`
    is the file as read, `choices` the answers given so far, both JSON; they
    are kept so a review can be left and taken up again."""
    __tablename__ = "supplier_imports"

    id         = db.Column(db.Integer,     primary_key=True)
    filename   = db.Column(db.String(200), nullable=False)
    as_of      = db.Column(db.String(10),  nullable=False)              # the day the balances stood on
    data       = db.Column(db.Text,        nullable=False)
    choices    = db.Column(db.Text,        nullable=False, default="{}")
    status     = db.Column(db.String(10),  nullable=False, default="draft")  # draft | done
    created_by = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)
    done_by    = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    done_at    = db.Column(db.DateTime,    nullable=True)

    author = db.relationship("User", foreign_keys=[created_by])


class BillingTag(db.Model):
    """A tarif: a named price that machines share. The machine carries the
    tag, dated; the tag carries its price, dated. Billing a day reads the
    machine's tag on that day, then that tag's price on that day — so thirty
    identical trucks are one tarif, and a price change is one new row that
    never moves a month already billed.

    `basis` says what the price counts: "unit" is per worked trip or hour;
    "month" is a monthly price, billed as price ÷ days of that very month ×
    days worked (a 28-day February divides by 28). `currency` is GNF or
    USD — a USD tarif bills in dollars and the invoice converts its total
    to GNF at the BCRG rate written on it.
    """
    __tablename__ = "billing_tags"

    id         = db.Column(db.Integer,     primary_key=True)
    name       = db.Column(db.String(80),  nullable=False, unique=True)
    basis      = db.Column(db.String(5),   nullable=False, default="unit", server_default="unit")  # unit | month
    currency   = db.Column(db.String(3),   nullable=False, default="GNF",  server_default="GNF")   # GNF | USD
    is_active  = db.Column(db.Boolean,     nullable=False, default=True)  # soft delete = archive
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)
    created_by = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)

    prices = db.relationship("BillingTagRate", back_populates="tag",
                             order_by="BillingTagRate.effective_from, BillingTagRate.id",
                             cascade="all, delete-orphan")


class BillingTagRate(db.Model):
    """One dated price of a tarif: GNF per worked unit (trip or hour,
    whichever the machine's category counts). Append-only: a new price is a
    new row with its date of effect; in force on a date = the row with the
    greatest effective_from on or before it.
    """
    __tablename__ = "billing_tag_rates"

    id             = db.Column(db.Integer,    primary_key=True)
    tag_id         = db.Column(db.Integer,    db.ForeignKey("billing_tags.id"), nullable=False, index=True)
    rate_per_unit  = db.Column(db.Numeric(18, 2),    nullable=False)              # GNF per trip / hour
    effective_from = db.Column(db.String(10), nullable=False)              # YYYY-MM-DD
    created_at     = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)
    created_by     = db.Column(db.Integer,    db.ForeignKey("users.id"), nullable=True)

    tag = db.relationship("BillingTag", back_populates="prices")


class VehicleTag(db.Model):
    """Which tarif a machine bills at, from a date. Append-only: a machine
    that changes tarif — a new client, a renegotiation — gets a new dated
    row, and a past month keeps billing on the tag it carried then.
    """
    __tablename__ = "vehicle_tags"

    id             = db.Column(db.Integer,    primary_key=True)
    vehicle_id     = db.Column(db.Integer,    db.ForeignKey("vehicles.id"),      nullable=False, index=True)
    tag_id         = db.Column(db.Integer,    db.ForeignKey("billing_tags.id"),  nullable=False, index=True)
    effective_from = db.Column(db.String(10), nullable=False)              # YYYY-MM-DD
    created_at     = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)
    created_by     = db.Column(db.Integer,    db.ForeignKey("users.id"), nullable=True)

    vehicle = db.relationship("Vehicle")
    tag     = db.relationship("BillingTag")


class ClientInvoice(db.Model):
    """A bill issued to a client for a month of its machines' work.

    Issuing freezes the month's math into lines: a later correction of a
    daily entry does not move a bill already sent. What a client owes is the
    total less what it has paid (ClientPayment, next); a cancelled bill is
    kept in the register, struck through, and frees its month.

    Numbers are FAC-2026-001, FAC-2026-002... per year of issue, given by the
    app when the bill is issued. Amounts are GNF with two decimals: a client
    may be billed 2 306 273 785,20.

    The period is a month (`period`, YYYY-MM, what the reports group by) and,
    for a bill written since free periods came, the exact days it covers
    (20 June to 20 July). A bill from before has only the month.
    """
    __tablename__ = "client_invoices"

    id         = db.Column(db.Integer,     primary_key=True)
    client_id  = db.Column(db.Integer,     db.ForeignKey("clients.id"), nullable=False, index=True)
    number     = db.Column(db.String(20),  nullable=False, unique=True)
    period     = db.Column(db.String(7),   nullable=False)               # YYYY-MM billed
    # What the client already owed when the app started, from the old books:
    # one per client, no lines, never printed. It is collected like any bill
    # and counts in what is owed, but it is not a sale of the period.
    is_opening = db.Column(db.Boolean,     nullable=False, default=False)
    date       = db.Column(db.String(10),  nullable=False)               # issue date
    due_date   = db.Column(db.String(10),  nullable=True)
    period_start = db.Column(db.String(10), nullable=True)               # YYYY-MM-DD, first day covered
    period_end   = db.Column(db.String(10), nullable=True)               # YYYY-MM-DD, last day covered
    total      = db.Column(db.Numeric(18, 2), nullable=False)
    # A bill written in dollars: its lines and fx_total are in `currency`,
    # and `total` above is the GNF the client owes, fixed once and for all
    # at the BCRG rate of the day, written here. A GNF bill leaves fx empty.
    currency   = db.Column(db.String(3),   nullable=False, default="GNF", server_default="GNF")
    fx_rate    = db.Column(db.Numeric(12, 4), nullable=True)             # GNF for 1 unit of currency
    fx_total   = db.Column(db.Numeric(18, 2), nullable=True)             # the total in `currency`
    status     = db.Column(db.String(12),  nullable=False, default="issued")  # issued | cancelled
    # What the bill is for, in the client's words ("Location juillet 2026"),
    # and the reference the client gave, a purchase order for instance.
    subject    = db.Column(db.String(120), nullable=True)
    client_ref = db.Column(db.String(60),  nullable=True)               # the client's purchase order
    # What the client's own paperwork asks to see on the bill: the contract
    # it falls under, whom it is for, and the hire it describes.
    contract_no    = db.Column(db.String(60),  nullable=True)
    attention      = db.Column(db.String(120), nullable=True)           # "Directeur Financier"
    equipments     = db.Column(db.String(120), nullable=True)           # "MACHINES/TRUCKS"
    work_purpose   = db.Column(db.String(80),  nullable=True)           # "Monthly hire"
    equipment_type = db.Column(db.String(80),  nullable=True)           # "MACHINES ET CAMIONS"
    availability   = db.Column(db.String(40),  nullable=True)
    intro          = db.Column(db.String(255), nullable=True)           # the line above the lines
    # Whom the client should call about this bill: the person who issued it,
    # by default, copied in so the bill still says so after they leave.
    contact_name  = db.Column(db.String(120), nullable=True)
    contact_phone = db.Column(db.String(60),  nullable=True)
    note       = db.Column(db.String(255), nullable=True)
    created_by = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    client   = db.relationship("Client")
    issuer   = db.relationship("User", foreign_keys=[created_by])
    lines    = db.relationship("ClientInvoiceLine", back_populates="invoice",
                               cascade="all, delete-orphan", order_by="ClientInvoiceLine.id")
    payments = db.relationship("ClientPayment", back_populates="invoice",
                               cascade="all, delete-orphan", order_by="ClientPayment.date, ClientPayment.id")

    @property
    def is_cancelled(self):
        return self.status == "cancelled"

    # ── What the client owes, in the money he owes it in ─────────────────
    # A dollar bill is owed in dollars (fx_total) and paid on a dollar
    # account; its GNF total, at the rate typed on it, is what the books
    # carry. A GNF bill is owed and paid in GNF.

    @property
    def owed_currency(self):
        return "USD" if self.currency == "USD" and self.fx_total is not None else "GNF"

    @property
    def owed_total(self):
        return self.fx_total if self.owed_currency == "USD" else (self.total or 0)

    def in_owed(self, payment):
        """A payment in the bill's own money. A GNF payment on a dollar bill
        (made before the dollar accounts) counts at the bill's rate."""
        amount = payment.amount or 0
        if self.owed_currency == "USD" and (payment.currency or "GNF") != "USD":
            return (Decimal(amount) / Decimal(self.fx_rate)).quantize(Decimal("0.01")) if self.fx_rate else Decimal(0)
        return amount

    @property
    def paid_amount(self):
        return sum((self.in_owed(p) for p in self.payments), Decimal(0))

    @property
    def remaining(self):
        return max((self.owed_total or 0) - self.paid_amount, 0)

    @property
    def pay_status(self):
        """paid | partial | unpaid | cancelled -- read off the payments,
        never stored, so it can never disagree with them."""
        if self.is_cancelled:
            return "cancelled"
        if self.remaining <= 0:
            return "paid"
        return "partial" if self.payments else "unpaid"

    def is_overdue(self, today):
        """Past its due date with money still owed."""
        return bool(self.due_date) and not self.is_cancelled and self.remaining > 0 and self.due_date < today


class ClientPayment(db.Model):
    """One payment received against a client's bill: when, how much, how, and
    on which of the company's accounts it arrived. Part payments add up; the
    bill's state is read off them."""
    __tablename__ = "client_payments"

    id         = db.Column(db.Integer,     primary_key=True)
    invoice_id = db.Column(db.Integer,     db.ForeignKey("client_invoices.id"), nullable=False, index=True)
    date       = db.Column(db.String(10),  nullable=False)   # YYYY-MM-DD
    amount     = db.Column(db.Numeric(18, 2), nullable=False)   # in `currency`, with cents
    # The money received: GNF, or USD on a dollar account for a dollar bill.
    # Payments made before dollar accounts existed are in GNF, even on a
    # dollar bill; they count at that bill's rate (ClientInvoice.paid_amount).
    currency   = db.Column(db.String(3),   nullable=False, default="GNF", server_default="GNF")
    method     = db.Column(db.String(20))                    # cash | mobile_money | transfer | cheque
    reference  = db.Column(db.String(60))                    # the client's transfer or cheque number
    # The paying-in slip or the cheque, scanned; shared by the lines of one
    # payment that settles several bills.
    photo_key  = db.Column(db.String(200))
    account_id = db.Column(db.Integer,     db.ForeignKey("cash_accounts.id"), nullable=True)
    # Several bills of one client settled by a single transfer: each gets
    # its own receipt, sharing this mark, shown as one line on the account.
    batch      = db.Column(db.String(32),  nullable=True, index=True)
    note       = db.Column(db.String(255))
    ledger_code = db.Column(db.String(12), index=True)      # the client's account at the time, for the journal
    created_by = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    invoice = db.relationship("ClientInvoice", back_populates="payments")
    account = db.relationship("CashAccount")


class ClientInvoiceLine(db.Model):
    """One line of a client's bill, of two kinds.

    A machine line: a machine, at one rate, for the units it worked at that
    rate over the period. A machine whose price changed mid-period has two
    lines. The code and category are copied in, so the line still reads if
    the machine is later renamed or removed.

    A free line: a heading, a description, a quantity, a unit price and a
    discount, typed as the client's paperwork wants it ("SAG Hard Rock
    Loading..., 1 × 2 306 273 785,20"). `units` is its quantity and `rate`
    its unit price."""
    __tablename__ = "client_invoice_lines"

    id             = db.Column(db.Integer,    primary_key=True)
    invoice_id     = db.Column(db.Integer,    db.ForeignKey("client_invoices.id"), nullable=False, index=True)
    kind           = db.Column(db.String(10), nullable=False, default="machine", server_default="machine")  # machine | free
    vehicle_id     = db.Column(db.Integer,    db.ForeignKey("vehicles.id"), nullable=True)
    vehicle_code   = db.Column(db.String(30), nullable=True)
    category_label = db.Column(db.String(80), nullable=True)
    unit_type      = db.Column(db.String(10), nullable=True)              # trips | hours
    title          = db.Column(db.String(160), nullable=True)            # a free line's heading
    description    = db.Column(db.Text,       nullable=True)             # a free line's text
    units          = db.Column(db.Float,      nullable=False)
    rate           = db.Column(db.Numeric(18, 2), nullable=False)        # GNF per unit
    discount       = db.Column(db.Numeric(18, 2), nullable=False, default=0, server_default="0")
    amount         = db.Column(db.Numeric(18, 2), nullable=False)
    ledger_code    = db.Column(db.String(12), nullable=True, index=True)  # the revenue account, for the journal

    invoice = db.relationship("ClientInvoice", back_populates="lines")
    vehicle = db.relationship("Vehicle")


@db.event.listens_for(Client, "before_insert")
def _client_code_on_insert(mapper, connection, target):
    """A client written without a code -- by a seed, a script, a test --
    still gets one, so the NOT NULL never bites and the numbering never has
    a gap. The form issues its own the same way; this is the net."""
    if target.code:
        return
    rows = connection.execute(
        db.select(Client.__table__.c.code)
        .where(Client.__table__.c.code.like("CL-%"))).fetchall()
    highest = 0
    for (code,) in rows:
        try:
            highest = max(highest, int(code[3:]))
        except (TypeError, ValueError):
            pass
    target.code = "CL-%03d" % (highest + 1)


# ── Workflow — approvals & audit ──────────────────────────────────────────────


class PendingChange(db.Model):
    """A change request awaiting review by a user with can_approve on the
    relevant fleet.
    """
    __tablename__ = "pending_changes"

    id            = db.Column(db.Integer, primary_key=True)
    requested_by  = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    requested_at  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    resource_type = db.Column(db.String(40), nullable=False)        # vehicle | daily_entry | maintenance_record | expense | fuel_distribution
    resource_id   = db.Column(db.Integer,    nullable=True)         # null for creates
    action        = db.Column(db.String(20), nullable=False)        # create | update | delete
    payload       = db.Column(db.JSON,       nullable=True)         # proposed state, empty for deletes
    reason        = db.Column(db.String(255), nullable=True)

    status         = db.Column(db.String(20), nullable=False, default="pending")  # pending | approved | rejected | cancelled
    reviewed_by    = db.Column(db.Integer,  db.ForeignKey("users.id"), nullable=True)
    reviewed_at    = db.Column(db.DateTime, nullable=True)
    review_note    = db.Column(db.String(255), nullable=True)

    fleet_id = db.Column(db.Integer, db.ForeignKey("fleets.id"), nullable=True)  # denormalized for queue scoping


class Notification(db.Model):
    """Something that happened to one person: their order was approved,
    their request refused. Kept until read.

    What waits for someone to act -- an order to sign, a request to settle
    -- is not stored here: it is read off the work itself each time, so it
    is gone the moment anyone does it."""
    __tablename__ = "notifications"

    id         = db.Column(db.Integer,     primary_key=True)
    user_id    = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=False, index=True)
    kind       = db.Column(db.String(40),  nullable=False)   # the text, as a translation key under notif.
    params     = db.Column(db.JSON,        nullable=True)    # what the text fills in: a number, a reason
    url        = db.Column(db.String(255), nullable=True)    # where opening it leads
    created_at = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)
    read_at    = db.Column(db.DateTime,    nullable=True)


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    id            = db.Column(db.Integer, primary_key=True)
    timestamp     = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    user_id       = db.Column(db.Integer,  db.ForeignKey("users.id"), nullable=True)
    username      = db.Column(db.String(120), nullable=False)        # snapshot, survives user rename
    actor_role    = db.Column(db.String(80),  nullable=True)         # snapshot of role at time of action
    fleet_id      = db.Column(db.Integer, db.ForeignKey("fleets.id"), nullable=True)

    action        = db.Column(db.String(30), nullable=False)         # CREATE | UPDATE | DELETE | APPROVE | REJECT | LOGIN | …
    resource_type = db.Column(db.String(40), nullable=False)
    resource_id   = db.Column(db.Integer, nullable=True)
    detail        = db.Column(db.String(255), nullable=True)
    ip_address    = db.Column(db.String(45),  nullable=True)


# ── Fuel — citernes & movements ───────────────────────────────────────────────


class Citerne(db.Model):
    """A ZONE fuel tanker (citerne à carburant): a mobile reservoir that fills
    up at the client, parks, and dispenses fuel to the engins. Its live stock
    is computed from its movements (never stored), so there is one source of
    truth. Soft-deleted via is_active; only active citernes appear in the
    daily fuel saisie.
    """
    __tablename__ = "citernes"
    __table_args__ = (db.UniqueConstraint("code", name="uq_citernes_code"),)

    id              = db.Column(db.Integer,     primary_key=True)
    code            = db.Column(db.String(30),  nullable=False)               # e.g. CIT-GO
    name            = db.Column(db.String(120), nullable=False)
    capacity_liters = db.Column(db.Integer,     nullable=False)
    fleet_id        = db.Column(db.Integer,     db.ForeignKey("fleets.id"), nullable=False)
    is_active       = db.Column(db.Boolean,     nullable=False, default=True)  # soft delete = archive
    photo_key       = db.Column(db.String(200), nullable=True)   # S3 object key of the citerne photo
    created_at      = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)
    created_by      = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)

    fleet     = db.relationship("Fleet")
    movements = db.relationship("FuelMovement", back_populates="citerne",
                                foreign_keys="FuelMovement.citerne_id",
                                cascade="all, delete-orphan")

    @property
    def stock(self):
        """Litres currently in the tank = rentrées − distributions, computed
        from the movement log. A citerne starts empty. Relevés and conso do NOT move the
        reservoir stock (a relevé is a measurement; conso is fuel the citerne
        took at the client for its own engine, never from its reservoir)."""
        return self.stock_as_of(None)

    def stock_as_of(self, date_str):
        """Reservoir stock counting only movements dated on/before `date_str`
        (None = all). Used both for the live stock and for a relevé's écart."""
        total = 0
        for m in self.movements:
            if date_str is not None and m.date > date_str:
                continue
            if m.kind == "rentree":
                total += m.liters
            elif m.kind == "distribution":
                total -= m.liters
        return total

    @staticmethod
    def instant(date_str, time_str=None):
        """Sort/compare key for a moment in the movement log: (date, time).
        A movement with no time counts as the start of its day, so a rentrée
        logged without an hour still serves any draw taken that day, while a
        draw without an hour is checked against the level at dawn — the same
        cautious reading the log had before times existed."""
        return (date_str, time_str or "00:00")

    def _reservoir_movements(self):
        """Movements that move the reservoir, oldest first — by date, then by
        time of day, then by entry order. Relevés and conso are left out: a
        relevé measures, and a conso is fuel taken at the client for the
        truck's own engine, never out of the tank."""
        return sorted((m for m in self.movements
                       if m.kind in ("rentree", "distribution")),
                      key=lambda m: self.instant(m.date, m.time) + (m.id or 0,))

    def _levels(self, date_str, time_str=None):
        """(level just before the moment `date_str` `time_str`, lowest from it
        on, highest from it on).

        Every check on a citerne needs these, never today's level: a movement
        carries a date and an hour, and it only shifts the levels from that
        moment onward — the one before it stays put. Comparing against `stock`,
        an undated total, is what let a back-dated draw empty a tank that was
        full months later, and a back-dated fill overflow one since emptied.

        The hour matters within a day: a rentrée at 08:00 is already in the
        tank for a draw at 14:00 the same day, so it belongs to `before`; a
        rentrée at 16:00 is not, and stays in the "after" run. Without a time
        the moment is the start of the day (see `instant`).

        `before` is 0 when nothing came earlier, and None when no date is given
        (over the whole history there is no such starting point). Lowest and
        highest are None when nothing is dated at or after the moment.
        """
        running = 0
        before = 0 if date_str is not None else None
        lowest = highest = None
        at = self.instant(date_str, time_str) if date_str is not None else None
        for m in self._reservoir_movements():
            delta = m.liters if m.kind == "rentree" else -m.liters
            if at is not None and self.instant(m.date, m.time) < at:
                running += delta
                before = running
                continue
            running += delta
            lowest = running if lowest is None else min(lowest, running)
            highest = running if highest is None else max(highest, running)
        return before, lowest, highest

    @staticmethod
    def _pick(pick, *values):
        vals = [v for v in values if v is not None]
        return pick(vals) if vals else 0

    def min_stock_from(self, date_str=None, time_str=None):
        """The lowest the tank gets from the moment `date_str` `time_str`
        onward. What a draw has to fit inside — a draw lowers the level from
        its own hour and every one after it, so a fill earlier that same day
        already counts."""
        before, lowest, _ = self._levels(date_str, time_str)
        return self._pick(min, before, lowest)

    def max_stock_from(self, date_str=None, time_str=None):
        """The highest the tank gets from the moment `date_str` `time_str`
        onward. What a fill has to leave room for under the capacity."""
        before, _, highest = self._levels(date_str, time_str)
        return self._pick(max, before, highest)

    def level_history(self):
        """[(movement, level after it)] oldest first.

        Cached on the instance: the movement table asks each row for its level,
        and recomputing the whole run per row would be quadratic.
        """
        cached = getattr(self, "_level_history", None)
        if cached is None:
            cached = []
            running = 0
            for m in self._reservoir_movements():
                running += m.liters if m.kind == "rentree" else -m.liters
                cached.append((m, running))
            self._level_history = cached
        return cached

    @property
    def anomaly(self):
        """How far out of its bounds this citerne has ever been, or None.

        A tank holds between nothing and its capacity. Entry does not enforce
        that — a fill logged late, a draw entered before its rentrée, and the
        figures cross the line for a while. What matters is that the crossing
        is visible with its date, so it can be traced back and settled, rather
        than sitting in a total nobody questions.
        """
        low = high = None
        for m, level in self.level_history():
            if level < 0 and (low is None or level < low[1]):
                low = (m.date, level)
            if level > self.capacity_liters and (high is None or level > high[1]):
                high = (m.date, level)
        if not low and not high:
            return None
        return {
            "low": low[1] if low else None,
            "low_date": low[0] if low else None,
            "high": high[1] if high else None,
            "high_date": high[0] if high else None,
            # An anomaly the current figure already shows needs no second
            # badge — this one says the history is out of range even when
            # today's level looks fine.
            "past_only": self.stock >= 0 and self.stock <= self.capacity_liters,
        }

    def peak_if_returned(self, date_str, liters, time_str=None):
        """Highest level the tank would reach if `liters` went back in from this
        date on — deleting a distribution. The level before it does not move,
        so it is compared as it stands rather than raised too."""
        before, _, highest = self._levels(date_str, time_str)
        return self._pick(max, before,
                          None if highest is None else highest + liters)

    def floor_if_removed(self, date_str, liters, time_str=None):
        """Lowest level the tank would fall to if `liters` came out from this
        date on — deleting a rentrée. Same reasoning in reverse."""
        before, lowest, _ = self._levels(date_str, time_str)
        return self._pick(min, before,
                          None if lowest is None else lowest - liters)



class FuelMovement(DriverLink, db.Model):
    """One dated fuel movement. `liters` is always positive; the sign is
    carried by `kind`:
        rentree       — the citerne filled up at the client (+)
        distribution  — an engin drew fuel from the citerne (−)
        releve        — a gauge reading; moves nothing
        conso         — fuel the citerne took for its own engine; moves nothing
        direct        — a machine filled straight at the client, no citerne
    A citerne starts empty; there is no opening-stock kind any more.
    """
    __tablename__ = "fuel_movements"

    id          = db.Column(db.Integer,     primary_key=True)
    # null for a "direct" fill — a bus takes fuel straight at the client, no citerne
    citerne_id  = db.Column(db.Integer,     db.ForeignKey("citernes.id"), nullable=True)
    kind        = db.Column(db.String(20),  nullable=False)                  # initial|rentree|distribution|releve|conso|direct
    date        = db.Column(db.String(10),  nullable=False)                  # YYYY-MM-DD
    time        = db.Column(db.String(5),   nullable=True)                   # HH:MM — when the fuel was actually taken (prises)
    liters      = db.Column(db.Integer,     nullable=False)                  # positive; sign from kind
    vehicle_id  = db.Column(db.Integer,     db.ForeignKey("vehicles.id"), nullable=True)  # the machine, for distributions
    # The driver: a link to his file, and the name as it was chosen then,
    # kept as a trace (see DriverLink).
    operator_text = db.Column("operator", db.String(120), nullable=True)
    driver_id     = db.Column(db.Integer, db.ForeignKey("staff.id"), nullable=True, index=True)
    note        = db.Column(db.String(255), nullable=True)
    created_by  = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at  = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    citerne = db.relationship("Citerne", back_populates="movements")
    vehicle = db.relationship("Vehicle")

    @property
    def level_after(self):
        """The citerne's level right after this movement, or None for the kinds
        that leave the reservoir alone (relevé, conso, direct)."""
        if not self.citerne or self.kind not in ("rentree", "distribution"):
            return None
        for m, level in self.citerne.level_history():
            if m.id == self.id:
                return level
        return None

    @property
    def out_of_range(self):
        """True when the tank stood outside [0, capacity] right after this
        movement — which is what makes the offending line findable."""
        level = self.level_after
        if level is None:
            return False
        return level < 0 or level > self.citerne.capacity_liters

    @property
    def ecart(self):
        """For a relevé: theoretical stock as of its date minus the physical
        reading. Positive = fuel missing (leak/theft/unlogged draw); negative =
        surplus. None for non-relevé movements."""
        if self.kind != "releve" or not self.citerne:
            return None
        return self.citerne.stock_as_of(self.date) - self.liters


# ── Parts store ───────────────────────────────────────────────────────────────


# Movements that take parts out of a store; every other kind brings them in
# (a count resets).
OUT_KINDS = ("sortie", "transfert_out")

# Who runs which store. A user named on a store works in it alone; a user
# with the stock permission and no store works in all of them.
store_managers = db.Table(
    "store_managers",
    db.Column("store_id", db.Integer, db.ForeignKey("stores.id", ondelete="CASCADE"), primary_key=True),
    db.Column("user_id", db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True),
)


class Store(db.Model):
    """A store of parts: the yard's, Siguiri's. Each is its own: the names of
    the parts are common, what it holds, pays and re-orders at is its own,
    and it shows only the parts it has had."""
    __tablename__ = "stores"

    id         = db.Column(db.Integer,    primary_key=True)
    name       = db.Column(db.String(80), nullable=False, unique=True)
    site_id    = db.Column(db.Integer,    db.ForeignKey("sites.id"), nullable=True)
    is_active  = db.Column(db.Boolean,    nullable=False, default=True)
    created_at = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)

    site     = db.relationship("Site")
    managers = db.relationship("User", secondary="store_managers", order_by="User.full_name",
                               backref=db.backref("stores", order_by="Store.name"))


class StockTransfer(db.Model):
    """Parts sent from one store to another, while the stores could send
    each other parts. They left the first at once (a transfert_out) and
    counted in the second once someone there said what actually arrived (a
    transfert_in of that quantity). No longer written: the stores are kept
    apart. The rows stay, so the movements they made keep their story."""
    __tablename__ = "stock_transfers"

    id             = db.Column(db.Integer,    primary_key=True)
    part_id        = db.Column(db.Integer,    db.ForeignKey("parts.id"), nullable=False, index=True)
    from_store_id  = db.Column(db.Integer,    db.ForeignKey("stores.id"), nullable=False)
    to_store_id    = db.Column(db.Integer,    db.ForeignKey("stores.id"), nullable=False)
    quantity       = db.Column(db.Float,      nullable=False)            # sent
    status         = db.Column(db.String(12), nullable=False, default="transit")  # transit | received
    sent_date      = db.Column(db.String(10), nullable=False)
    sent_by        = db.Column(db.Integer,    db.ForeignKey("users.id"), nullable=True)
    note           = db.Column(db.String(255))
    received_quantity = db.Column(db.Float,   nullable=True)
    received_date  = db.Column(db.String(10), nullable=True)
    received_by    = db.Column(db.Integer,    db.ForeignKey("users.id"), nullable=True)
    received_note  = db.Column(db.String(255))
    out_movement_id = db.Column(db.Integer,   db.ForeignKey("stock_movements.id"), nullable=True)
    in_movement_id  = db.Column(db.Integer,   db.ForeignKey("stock_movements.id"), nullable=True)
    created_at     = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)

    part       = db.relationship("Part", backref=db.backref("transfers", lazy="select"))
    from_store = db.relationship("Store", foreign_keys=[from_store_id])
    to_store   = db.relationship("Store", foreign_keys=[to_store_id])
    sender     = db.relationship("User", foreign_keys=[sent_by])
    receiver   = db.relationship("User", foreign_keys=[received_by])
    out_movement = db.relationship("StockMovement", foreign_keys=[out_movement_id])
    in_movement  = db.relationship("StockMovement", foreign_keys=[in_movement_id])

    @property
    def gap(self):
        """Sent minus received, once received: positive = some went missing."""
        if self.received_quantity is None:
            return None
        return self.quantity - self.received_quantity


class PartUnit(db.Model):
    """A unit, kept by the store itself: pièce, litre, kg, jeu, fût,
    carton... A part stores the code of the one it counts in; every screen
    prints the name. What one unit makes of another is a UnitConversion,
    kept apart. The four starters are seeded; the rest is theirs to add.
    A unit in use is archived, never deleted."""
    __tablename__ = "part_units"

    id         = db.Column(db.Integer,    primary_key=True)
    code       = db.Column(db.String(20), nullable=False, unique=True)
    name       = db.Column(db.String(40), nullable=False, unique=True)
    sort_order = db.Column(db.Integer,    nullable=False, default=0)
    is_active  = db.Column(db.Boolean,    nullable=False, default=True)
    created_at = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)


class UnitConversion(db.Model):
    """"1 fût = 200 litre": how many of one unit another makes. Defined
    once, it lets an order line for a part counting in litres be written
    in fûts, and the receipt convert back. One row per pair, the larger
    unit first."""
    __tablename__ = "unit_conversions"

    id         = db.Column(db.Integer,    primary_key=True)
    from_code  = db.Column(db.String(20), nullable=False, index=True)   # the unit bought in
    to_code    = db.Column(db.String(20), nullable=False, index=True)   # the unit counted in
    factor     = db.Column(db.Float,      nullable=False)               # how many to_code in one from_code
    created_at = db.Column(db.DateTime,   nullable=False, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint("from_code", "to_code", name="uq_unit_conversion_pair"),)


class Part(db.Model):
    """A maintenance part. The name is common to every store, so the same
    oil reads the same everywhere; everything else is each store's own: what
    it holds, what it paid, the level it re-orders at. A store only shows the
    parts it has had.

    Like a Citerne, it carries no quantity of its own: what is on hand is
    computed from its movements, so the figure on screen and the history can
    never disagree. Soft-deleted via is_active.
    """
    __tablename__ = "parts"

    id            = db.Column(db.Integer,     primary_key=True)
    name          = db.Column(db.String(120), nullable=False)                  # e.g. Filtre à huile Perkins
    # The unit the store counts and hands it out in. What it is bought in
    # is chosen per order line, among the buying units that convert to this.
    unit          = db.Column(db.String(20),  nullable=False, default="piece")  # a PartUnit code
    photo_key     = db.Column(db.String(200), nullable=True)
    is_active     = db.Column(db.Boolean,     nullable=False, default=True)     # soft delete = archive
    created_at    = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)
    created_by    = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)

    movements = db.relationship("StockMovement", back_populates="part",
                                foreign_keys="StockMovement.part_id",
                                cascade="all, delete-orphan")
    # The level each store re-orders it at, set by that store.
    levels = db.relationship("PartStoreLevel", back_populates="part", cascade="all, delete-orphan")

    def _ordered_movements(self):
        return sorted(self.movements, key=lambda m: (m.date, m.id or 0))

    @property
    def quantity(self):
        """What is on hand right now, every store together."""
        return self.quantity_as_of(None)

    def quantity_as_of(self, date_str, store_id=None):
        """Quantity counting only movements dated on/before `date_str`
        (None = all), in one store or (store_id None) in all of them. A
        physical count is a reset point for its own store: whatever was
        counted there replaces that store's running figure.
        """
        per = self.quantities_as_of(date_str)
        if store_id is not None:
            return per.get(store_id, 0.0)
        return sum(per.values())

    def quantities_as_of(self, date_str=None):
        """{store_id: quantity} on/before `date_str`. Parts in transit
        between stores are in neither: they left one and have not reached
        the other yet."""
        per = {}
        for m in self._ordered_movements():
            if date_str is not None and m.date > date_str:
                continue
            sid = m.store_id
            if m.kind == "inventaire":
                per[sid] = m.quantity
            elif m.kind in OUT_KINDS:
                per[sid] = per.get(sid, 0.0) - m.quantity
            else:                      # initial | entree | retour | transfert_in
                per[sid] = per.get(sid, 0.0) + m.quantity
        return per

    @property
    def quantities(self):
        return self.quantities_as_of(None)

    def quantity_in(self, store_id):
        return self.quantities.get(store_id, 0.0)

    def store_ids(self):
        """The stores that have had this part: moved it, or put it in their list."""
        return {m.store_id for m in self.movements if m.store_id} | {lv.store_id for lv in self.levels}

    def reorder_level_in(self, store_id):
        lv = next((lv for lv in self.levels if lv.store_id == store_id), None)
        return lv.reorder_level if lv else None

    def below_reorder_in(self, store_id):
        """Time to re-order in this store, at the level this store set."""
        level = self.reorder_level_in(store_id)
        return level is not None and self.quantity_in(store_id) <= level

    @property
    def opening_quantity(self):
        """The opening balance (the 'initial' movement), what the part form
        edits — distinct from `quantity`, which later movements have moved."""
        for m in self.movements:
            if m.kind == "initial":
                return m.quantity
        return 0

    def average_cost_as_of(self, date_str=None, store_id=None):
        """Weighted average cost of one unit, over everything that came in on or
        before `date_str` -- into one store, or (store_id None) into all of
        them. This is what a sortie is valued at, at its own store's prices --
        computed once, then frozen on the movement, so a later purchase can
        never change what a past service cost.

        Every price in here belongs to real parts: what the opening stock was
        declared to be worth, what each receipt actually cost and, in one
        store, what parts once sent to it from another were worth when they
        left. There is no catalogue price to drift out of date. Falls back to
        the last price paid when nothing is left to average, and to None when
        the part has never been priced at all.
        """
        qty, value = 0.0, Decimal(0)
        last_price = None
        for m in self._ordered_movements():
            if date_str is not None and m.date > date_str:
                continue
            if store_id is not None and m.store_id != store_id:
                continue
            if m.kind in ("initial", "entree"):
                price = m.unit_price
            elif m.kind == "transfert_in" and store_id is not None:
                price = m.unit_value
            else:
                price = None
            if price is not None:
                qty += m.quantity
                value += times(price, m.quantity)
                last_price = price
        if qty > 0:
            return cents(value / Decimal(str(qty)))
        return last_price

    @property
    def last_purchase_price(self):
        """The most recent price paid for this part — what pre-fills the next
        receipt. Receipts win over the opening stock whatever the dates say: the
        opening row is a declaration carrying the day it was typed, so it would
        otherwise mask every receipt logged for an earlier date. Falls back to
        the opening price, then to None for a part nobody has priced.
        """
        price = None
        for m in self._ordered_movements():
            if m.kind == "entree" and m.unit_price is not None:
                price = m.unit_price
        if price is not None:
            return price
        opening = next((m for m in self.movements if m.kind == "initial"), None)
        return opening.unit_price if opening else None

    def value_in(self, store_id):
        """What one store's shelf of it is worth, at that store's own prices;
        None when that store has never priced it."""
        avg = self.average_cost_as_of(None, store_id)
        return times(self.quantity_in(store_id), avg) if avg is not None else None

    def below_reorder_among(self, store_ids):
        """True when one of these stores has reached the level it set."""
        return any(self.below_reorder_in(sid) for sid in store_ids)

    def status_in(self, store_id):
        """Where one store stands with it: "out" when nothing is left, "low"
        once at the level it re-orders at, "ok" otherwise."""
        if self.quantity_in(store_id) <= 1e-9:
            return "out"
        return "low" if self.below_reorder_in(store_id) else "ok"


class PartStoreLevel(db.Model):
    """A part in one store's list, and the level that store re-orders it at
    (none: never flagged). Each store sets its own: what one store keeps on
    its shelf says nothing about another's. A store also lists the parts it
    has moved, row or not."""
    __tablename__ = "part_store_levels"
    __table_args__ = (db.UniqueConstraint("part_id", "store_id"),)

    id            = db.Column(db.Integer, primary_key=True)
    part_id       = db.Column(db.Integer, db.ForeignKey("parts.id"), nullable=False, index=True)
    store_id      = db.Column(db.Integer, db.ForeignKey("stores.id"), nullable=False, index=True)
    reorder_level = db.Column(db.Float,   nullable=True)

    part  = db.relationship("Part", back_populates="levels")
    store = db.relationship("Store")


class StockMovement(db.Model):
    """One dated movement of a part. `quantity` is always positive; the sign is
    carried by `kind`:
        initial     — opening stock, set when the part is created (+)
        entree      — parts received (+); the only kind that costs money, so the
                      only one mirrored into the ledger as an Expense
        sortie      — parts issued for a service (−), linked to its record
        retour      — parts brought back unused (+)
        inventaire  — a physical count; resets the running quantity to what was
                      counted (see Part.quantity_as_of)
        transfert_out — sent to another store (−), see StockTransfer
        transfert_in  — received from another store (+), once confirmed there

    Two price columns, and they mean different things: `unit_price` is what was
    actually paid on an entrée, `unit_value` is the weighted average frozen on a
    sortie. Keeping both is what lets the valuation method change later without
    rewriting a single past figure.
    """
    __tablename__ = "stock_movements"

    id          = db.Column(db.Integer,     primary_key=True)
    part_id     = db.Column(db.Integer,     db.ForeignKey("parts.id"), nullable=False)
    # The store the parts came into or left. Every movement has one.
    store_id    = db.Column(db.Integer,     db.ForeignKey("stores.id"), nullable=True, index=True)
    kind        = db.Column(db.String(20),  nullable=False)   # initial|entree|sortie|retour|inventaire|transfert_out|transfert_in
    date        = db.Column(db.String(10),  nullable=False)   # YYYY-MM-DD
    quantity    = db.Column(db.Float,       nullable=False)   # positive; sign from kind
    unit_price  = db.Column(db.Numeric(18, 2),     nullable=True)    # GNF paid — entrée / initial
    unit_value  = db.Column(db.Numeric(18, 2),     nullable=True)    # GNF frozen average — sortie / retour
    supplier    = db.Column(db.String(120), nullable=True)
    note        = db.Column(db.String(255), nullable=True)
    # Set on a sortie (or a retour): the service the parts went to
    maintenance_record_id = db.Column(db.Integer, db.ForeignKey("maintenance_records.id"), nullable=True)
    # ...and which of that record's services they were for.
    service_type = db.Column(db.String(40), nullable=True)
    # Set when this receipt came in against a purchase order line. Its money
    # side is the supplier's bill, not a cash-box expense.
    purchase_line_id = db.Column(db.Integer, db.ForeignKey("purchase_order_lines.id"), nullable=True)
    created_by  = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at  = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    part   = db.relationship("Part", back_populates="movements",
                             foreign_keys=[part_id])
    store  = db.relationship("Store")
    record = db.relationship("MaintenanceRecord", back_populates="part_movements",
                             foreign_keys=[maintenance_record_id])
    # An entrée's cost lives in the money ledger, not here — same arrangement as
    # a service and its expense, so the two can never disagree.
    expense = db.relationship(
        "Expense", uselist=False,
        primaryjoin="Expense.stock_movement_id == StockMovement.id",
        foreign_keys="Expense.stock_movement_id",
        cascade="all, delete-orphan",
    )

    @property
    def value(self):
        """What this movement is worth in GNF, or None when no price is known."""
        price = self.unit_price if self.unit_price is not None else self.unit_value
        return times(price, self.quantity) if price is not None else None

    @property
    def ecart(self):
        """For a physical count: what was on the shelf before it, minus what was
        counted. Positive = the count came up short. None for other kinds."""
        if self.kind != "inventaire" or not self.part:
            return None
        expected = 0.0
        for m in self.part._ordered_movements():
            if (m.date, m.id or 0) >= (self.date, self.id or 0) or m.store_id != self.store_id:
                continue
            if m.kind == "inventaire":
                expected = m.quantity
            elif m.kind in OUT_KINDS:
                expected -= m.quantity
            else:
                expected += m.quantity
        return expected - self.quantity


# ── Finance — plan comptable ──────────────────────────────────────────────────


class LedgerAccount(db.Model):
    """One account of the plan comptable.

    The SYSCOHADA révisé chart -- the plan every company in Guinea keeps its
    books on -- is seeded from data/plan_comptable_syscohada.csv on every
    boot, so each installation starts with the same 1,300-odd accounts. The
    company adds its own under any of them: one per supplier under 4011, one
    per bank under 521. A standard account is never edited or deleted, only
    hidden; a company account can be renamed, and removed while unused.

    `parent_code` is the nearest account above it in the chart (245 for 2451,
    24 for 245), so a class can be shown as a tree without parsing codes.
    """
    __tablename__ = "ledger_accounts"

    id          = db.Column(db.Integer,     primary_key=True)
    code        = db.Column(db.String(12),  nullable=False, unique=True)
    label       = db.Column(db.String(200), nullable=False)
    klass       = db.Column(db.Integer,     nullable=False)   # 1..9, the code's first digit
    parent_code = db.Column(db.String(12),  nullable=True, index=True)
    is_standard = db.Column(db.Boolean,     nullable=False, default=False)  # from the SYSCOHADA file
    is_active   = db.Column(db.Boolean,     nullable=False, default=True)
    # The finance team's shortlist: the accounts a line of the Caisse, a
    # supplier bill or a client invoice can be coded to. The pickers on those
    # pages list these and nothing else, so 1,300 accounts never land in a
    # dropdown. A company account is used from the day it is added.
    is_used     = db.Column(db.Boolean,     nullable=False, default=False, server_default=db.false())
    created_by  = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    created_at  = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    @property
    def depth(self):
        return len(self.code)

    def __repr__(self):
        return f"<LedgerAccount {self.code} {self.label!r}>"


# ── Bons de commande ─────────────────────────────────────────────────────────


class PurchaseOrder(db.Model):
    """What the store orders from a supplier, and who signed it.

    Three signatures: logistics, finance, then the gerant (only once a role
    carries the gerant's box), each a user and a time. The status follows
    them: pending logistics, pending finance, pending manager, approved; or
    rejected, with who, when and why. Totals are stored when the lines are written, so the register
    never adds them up row by row.
    """
    __tablename__ = "purchase_orders"

    id             = db.Column(db.Integer,     primary_key=True)
    number         = db.Column(db.String(20),  nullable=False, unique=True)   # BC-2026-001
    supplier_id    = db.Column(db.Integer,     db.ForeignKey("suppliers.id"), nullable=False, index=True)
    date           = db.Column(db.String(10),  nullable=False)
    status         = db.Column(db.String(20),  nullable=False, default="pending_logistics")
    requested_by   = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    # The store the order is delivered to; only its people receive it.
    store_id       = db.Column(db.Integer,     db.ForeignKey("stores.id"), nullable=True)
    # The store's request it was drawn from, if any (see PurchaseRequest).
    request_id     = db.Column(db.Integer,     db.ForeignKey("purchase_requests.id"), nullable=True, index=True)
    requester_name = db.Column(db.String(120), nullable=True)    # copied in, for the sheet
    requester_phone = db.Column(db.String(60), nullable=True)
    logistics_by   = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    logistics_at   = db.Column(db.DateTime,    nullable=True)
    finance_by     = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    finance_at     = db.Column(db.DateTime,    nullable=True)
    manager_by     = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    manager_at     = db.Column(db.DateTime,    nullable=True)
    rejected_by    = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    rejected_at    = db.Column(db.DateTime,    nullable=True)
    rejected_reason = db.Column(db.String(255), nullable=True)
    rejections     = db.Column(db.Integer,     nullable=False, default=0)   # how many times it was sent back
    total_gross    = db.Column(db.Numeric(18, 2),     nullable=False, default=0)   # before discounts
    total_discount = db.Column(db.Numeric(18, 2),     nullable=False, default=0)
    total          = db.Column(db.Numeric(18, 2),     nullable=False, default=0)
    note           = db.Column(db.String(255), nullable=True)
    created_at     = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    supplier         = db.relationship("Supplier")
    store            = db.relationship("Store")
    request          = db.relationship("PurchaseRequest", back_populates="orders")
    requester        = db.relationship("User", foreign_keys=[requested_by])
    logistics_signer = db.relationship("User", foreign_keys=[logistics_by])
    finance_signer   = db.relationship("User", foreign_keys=[finance_by])
    manager_signer   = db.relationship("User", foreign_keys=[manager_by])
    rejecter         = db.relationship("User", foreign_keys=[rejected_by])
    lines = db.relationship("PurchaseOrderLine", back_populates="order",
                            cascade="all, delete-orphan", order_by="PurchaseOrderLine.id")

    @property
    def approved_at(self):
        """When the last signature fell: the gerant's, or finance's on an
        order approved before that step existed (or while no role has it)."""
        return self.manager_at or self.finance_at

    @property
    def machines(self):
        """Every machine any of the lines is for, once each, by code."""
        seen = {}
        for l in self.lines:
            for v in l.vehicles:
                seen[v.id] = v
        return sorted(seen.values(), key=lambda v: v.code)

    @property
    def same_machines(self):
        """The machines when every line names the same ones (and some), so a
        sheet can say them once; None otherwise."""
        sets = {tuple(v.id for v in l.vehicles) for l in self.lines}
        return self.lines[0].vehicles if len(sets) == 1 and self.lines and self.lines[0].vehicles else None

    @property
    def linked_requests(self):
        """The stores' requests this order answers, read off its lines. The
        header's request_id only keeps the one request of a simple order."""
        seen = {}
        if self.request is not None:
            seen[self.request.id] = self.request
        for l in self.lines:
            rl = l.request_line
            if rl is not None and rl.request is not None:
                seen[rl.request.id] = rl.request
        return sorted(seen.values(), key=lambda r: r.id)

    @property
    def requester_tel(self):
        """The phone of whoever made the order, as their account has it now;
        the copy taken at the time stands in if the account is gone (an
        e-mail stored there by older orders is not a phone, so it is left)."""
        if self.requester and self.requester.phone:
            return self.requester.phone
        p = self.requester_phone or ""
        return p if p and "@" not in p else None

    @property
    def received_value(self):
        """What has come in, priced as the lines were: received units × the
        line's unit cost, plus a non-stock line once it is ticked off."""
        total = 0
        for l in self.lines:
            if l.part_id:
                total += times(l.received_qty or 0, l.stock_unit_price or 0)
            elif l.received_qty:
                total += l.amount
        return total

    @property
    def invoiced_total(self):
        return sum(i.amount or 0 for i in self.invoices)


# Which machines an order line is for: none, one or several.
purchase_order_line_vehicles = db.Table(
    "purchase_order_line_vehicles",
    db.Column("line_id", db.Integer, db.ForeignKey("purchase_order_lines.id", ondelete="CASCADE"), primary_key=True),
    db.Column("vehicle_id", db.Integer, db.ForeignKey("vehicles.id", ondelete="CASCADE"), primary_key=True, index=True),
)


class PurchaseOrderLine(db.Model):
    """One line: a part from the catalogue or a free description, the
    quantity, the unit price, the discount as an amount, and the line's
    amount after it."""
    __tablename__ = "purchase_order_lines"

    id          = db.Column(db.Integer,     primary_key=True)
    order_id    = db.Column(db.Integer,     db.ForeignKey("purchase_orders.id"), nullable=False, index=True)
    part_id     = db.Column(db.Integer,     db.ForeignKey("parts.id"), nullable=True)
    description = db.Column(db.String(160), nullable=False)
    reference   = db.Column(db.String(60),  nullable=True)
    quantity    = db.Column(db.Float,       nullable=False)   # in the buying unit
    # What the line is bought in: a buying unit's code (fût, carton) and how
    # many of the part's unit one makes, as it was when the line was
    # written; empty and 1 when bought in the part's own unit.
    buy_unit    = db.Column(db.String(20),  nullable=True)
    factor      = db.Column(db.Float,       nullable=False, default=1)
    unit_price  = db.Column(db.Numeric(18, 2),     nullable=False)   # GNF, per buying unit
    discount    = db.Column(db.Numeric(18, 2),     nullable=False, default=0)   # GNF, on the line
    amount      = db.Column(db.Numeric(18, 2),     nullable=False)   # quantity × price − discount
    received_qty = db.Column(db.Float,      nullable=False, default=0)   # in the part's unit
    # For a line that is a new article, not yet in the catalogue: the unit it
    # will be counted in once it is created at receipt.
    new_unit    = db.Column(db.String(20),  nullable=True)
    # The line of the store's request it answers, if any.
    request_line_id = db.Column(db.Integer, db.ForeignKey("purchase_request_lines.id"), nullable=True, index=True)

    order = db.relationship("PurchaseOrder", back_populates="lines")
    part  = db.relationship("Part")
    request_line = db.relationship("PurchaseRequestLine", back_populates="order_lines")
    receipts = db.relationship("StockMovement", backref="purchase_line")
    # The machines the line is for, if any. A link only: the cost reaches a
    # machine when the part leaves the store for it, never from the order.
    vehicles = db.relationship("Vehicle", secondary="purchase_order_line_vehicles",
                               order_by="Vehicle.code")

    @property
    def stock_qty(self):
        """The line in the store's own unit: quantity × what one buying
        unit makes."""
        return self.quantity * (self.factor or 1)

    @property
    def remaining_qty(self):
        return max(self.stock_qty - (self.received_qty or 0), 0)

    @property
    def stock_unit_price(self):
        """What one unit of stock cost on this line, discount included."""
        return cents(Decimal(str(self.amount)) / Decimal(str(self.stock_qty))) if self.stock_qty else self.unit_price

    @property
    def receive_store_id(self):
        """The store this line lands in: the one whose request asked for it,
        else the order's own. One order may gather several stores' requests,
        so the store is the line's, not the order's."""
        if self.request_line is not None and self.request_line.request is not None:
            return self.request_line.request.store_id
        return self.order.store_id if self.order else None

    @property
    def receive_store(self):
        if self.request_line is not None and self.request_line.request is not None:
            return self.request_line.request.store
        return self.order.store if self.order else None


class PurchaseRequest(db.Model):
    """A store's request for articles: what it needs and how many, nothing
    about suppliers or prices. The head of logistics turns it into one or
    more purchase orders, a supplier each, and may close what is left or
    refuse the whole of it. What has been ordered is read off the order
    lines that answer it, so deleting an order gives the quantity back."""
    __tablename__ = "purchase_requests"

    id            = db.Column(db.Integer,     primary_key=True)
    number        = db.Column(db.String(20),  nullable=False, unique=True)   # DA-2026-001
    store_id      = db.Column(db.Integer,     db.ForeignKey("stores.id"), nullable=False, index=True)
    date          = db.Column(db.String(10),  nullable=False)
    note          = db.Column(db.String(255), nullable=True)
    # open while orders are being drawn from it; closed or rejected by logistics.
    status        = db.Column(db.String(12),  nullable=False, default="open")
    requested_by  = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    requester_name = db.Column(db.String(120), nullable=True)
    decided_by    = db.Column(db.Integer,     db.ForeignKey("users.id"), nullable=True)
    decided_at    = db.Column(db.DateTime,    nullable=True)
    reason        = db.Column(db.String(255), nullable=True)     # why it was refused or closed
    created_at    = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    store     = db.relationship("Store")
    requester = db.relationship("User", foreign_keys=[requested_by])
    decider   = db.relationship("User", foreign_keys=[decided_by])
    lines     = db.relationship("PurchaseRequestLine", back_populates="request",
                                cascade="all, delete-orphan", order_by="PurchaseRequestLine.id")
    orders    = db.relationship("PurchaseOrder", back_populates="request",
                                order_by="PurchaseOrder.id")

    @property
    def ordered_any(self):
        return any(l.ordered_qty > 1e-9 for l in self.lines)

    @property
    def fully_ordered(self):
        return bool(self.lines) and all(l.remaining_qty <= 1e-9 for l in self.lines)

    @property
    def linked_orders(self):
        """Every order holding a line that answers this request, even when
        the order gathers other requests too."""
        seen = {o.id: o for o in self.orders}
        for l in self.lines:
            for ol in l.order_lines:
                if ol.order is not None:
                    seen[ol.order.id] = ol.order
        return sorted(seen.values(), key=lambda o: o.id)

    @property
    def state(self):
        """What the list shows: rejected, closed, ordered, partial or waiting."""
        if self.status in ("rejected", "closed"):
            return self.status
        if self.fully_ordered:
            return "ordered"
        return "partial" if self.ordered_any else "waiting"


class PurchaseRequestLine(db.Model):
    """One article asked for: from the catalogue or a new name with its
    unit, how many, in which unit, and the machines it is for."""
    __tablename__ = "purchase_request_lines"

    id          = db.Column(db.Integer,     primary_key=True)
    request_id  = db.Column(db.Integer,     db.ForeignKey("purchase_requests.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    part_id     = db.Column(db.Integer,     db.ForeignKey("parts.id"), nullable=True)
    description = db.Column(db.String(160), nullable=False)
    reference   = db.Column(db.String(60),  nullable=True)
    quantity    = db.Column(db.Float,       nullable=False)     # in the unit asked in
    buy_unit    = db.Column(db.String(20),  nullable=True)      # a buying unit's code, or empty
    factor      = db.Column(db.Float,       nullable=False, default=1)
    new_unit    = db.Column(db.String(20),  nullable=True)      # for a new article
    vehicle_ids = db.Column(db.String(255), nullable=True)      # "3,7,12", the machines it is for

    request     = db.relationship("PurchaseRequest", back_populates="lines")
    part        = db.relationship("Part")
    order_lines = db.relationship("PurchaseOrderLine", back_populates="request_line")

    @property
    def stock_qty(self):
        return self.quantity * (self.factor or 1)

    @property
    def ordered_qty(self):
        """What the orders drawn from it carry, in the store's unit."""
        return sum(ol.stock_qty for ol in self.order_lines)

    @property
    def remaining_qty(self):
        return max(self.stock_qty - self.ordered_qty, 0)


# ── Config & system ───────────────────────────────────────────────────────────


class AppSetting(db.Model):
    """Singleton-style key/value settings (grace_period_minutes, etc.)
    edited from /admin/settings by super admin only.
    """
    __tablename__ = "app_settings"

    key        = db.Column(db.String(50), primary_key=True)
    value      = db.Column(db.String(255), nullable=False)
    label      = db.Column(db.String(120), nullable=False)
    category   = db.Column(db.String(40),  nullable=False, default="general")
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.Integer,  db.ForeignKey("users.id"), nullable=True)
