# app/models/user.py
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import event

from app.extensions import db, bcrypt
# from app.models import Role


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), unique=False, nullable=False)
    login_username = db.Column(db.String(100), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.Text, nullable=False)
    mobile = db.Column(db.String(20), unique=False, nullable=False)
    wp_mobile = db.Column(db.String(20), unique=False, nullable=False)
    emp_code = db.Column(db.String(20), unique=False, nullable=False)
    signature = db.Column(db.String(255))
    profile_picture = db.Column(db.String(255))
    # Only for a login WITHOUT an employee record; otherwise HR's employee record keeps them.
    # Read and write through app/modules/hr/employee/personal.py.
    date_of_birth = db.Column(db.Date)
    gender = db.Column(db.String(20))

    #  set password
    def set_password(self, password):
        self.password_hash = bcrypt.generate_password_hash(password).decode('utf-8')

    #  check password
    def check_password(self, password):
        return bcrypt.check_password_hash(self.password_hash, password)

    def set_hr_password(self, password):
        self.hr_password_hash = bcrypt.generate_password_hash(password).decode('utf-8')

    def check_hr_password(self, password):
        return bool(self.hr_password_hash) and bcrypt.check_password_hash(self.hr_password_hash, password)



    is_active = db.Column(db.Boolean, default=True)
    # True = this login deliberately has no employee record (outside staff, test / system logins).
    # The user ↔ employee sync then never links or creates one for it.
    employee_opt_out = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())

    # May log in as HR (app/modules/hr/access.py). Set only by the super admin, together with a login of
    # its own: a mail ID (lower case) and password. The normal login ID never opens HR.
    hr_access = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    hr_payroll = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())   # + salary pages
    hr_login_email = db.Column(db.String(120), unique=True)
    hr_password_hash = db.Column(db.Text)

    global_role_id = db.Column(db.Integer, db.ForeignKey("roles.id"))

    created_at = db.Column(db.DateTime, server_default=db.func.now())


    # relationships
    global_role = db.relationship("Role", backref="users")

def _build_login_username(target):
    cl_user = target.username.replace(" ", "").lower()
    target.login_username = f"{cl_user}_{target.emp_code}"

@event.listens_for(User, "before_insert")
def gen_login_username(mapper, connection, target):
    assert_master_untouched(target, connection)
    _build_login_username(target)

@event.listens_for(User, "before_update")
def sync_login_username(mapper, connection, target):
    assert_master_untouched(target, connection)
    assert_emp_code_unchanged(target, connection)
    _build_login_username(target)


def assert_emp_code_unchanged(target, connection):
    """Employee code is immutable once saved: block any change at flush time,
    whatever code path (API, script, bulk job) tried to make it. The stored value
    is read from the DB because the in-memory 'before' value may be expired."""
    from sqlalchemy import inspect, select
    hist = inspect(target).attrs.emp_code.history
    if not hist.added:
        return
    table = type(target).__table__
    stored = connection.execute(
        select(table.c.emp_code).where(table.c.id == target.id)
    ).scalar()
    if stored and target.emp_code != stored:
        raise ValueError("Employee code cannot be changed once saved")


# Master IDs (role "master") can enter every account, so no API may make one, turn a user into
# one, or change one's login. Only scripts/master_id.py does, inside `master_changes_allowed()`.
_master_changes = ContextVar("master_changes_allowed", default=False)


@contextmanager
def master_changes_allowed():
    token = _master_changes.set(True)
    try:
        yield
    finally:
        _master_changes.reset(token)


def assert_master_untouched(target, connection):
    if _master_changes.get():
        return
    from sqlalchemy import select
    from app.models.role import Role
    roles, users = Role.__table__, type(target).__table__
    master_id = connection.execute(select(roles.c.id).where(roles.c.name == "master")).scalar()
    if master_id is None:
        return
    stored = connection.execute(
        select(users.c.global_role_id).where(users.c.id == target.id)
    ).scalar() if target.id else None
    if master_id in (target.global_role_id, stored):
        raise ValueError("A master ID can only be made or changed on the server (scripts/master_id.py)")
