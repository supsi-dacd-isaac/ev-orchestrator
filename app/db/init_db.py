import uuid

from sqlalchemy.orm import Session

from app.config import ADMIN_INIT_COMPANY, ADMIN_INIT_PASSWORD, ADMIN_INIT_USER
from app.db.migrate import upgrade
from app.db.session import engine
from app.models import Chargers, Owners
from app.services.common.auth import hash_password
from app.services.common.constants import GENERIC_CHARGER_ID


def init_db():
    # The transaction lock also serializes first-admin creation across replicas.
    with engine.begin() as conn:
        upgrade(conn)
        with Session(bind=conn) as db, db.begin():
            _seed_admin(db)


def _seed_admin(db: Session):
    """Seed only an empty installation. The outer transaction owns the commit."""
    if db.query(Owners).first() is not None:
        return  # table already has data, skip seeding

    if not ADMIN_INIT_PASSWORD:
        print(
            "WARNING: ADMIN_INIT_PASSWORD is not set. "
            "Skipping admin seed. Set it in .env or as an environment variable."
        )
        return

    admin = Owners(
        id=uuid.uuid4(),
        user=ADMIN_INIT_USER,
        password=hash_password(ADMIN_INIT_PASSWORD),
        company_name=ADMIN_INIT_COMPANY,
        type="global",
        role="admin",
    )
    db.add(admin)
    db.flush()  # make admin.id available for the charger FK

    generic_charger = Chargers(
        id=uuid.UUID(GENERIC_CHARGER_ID),
        name="_generic",
        type="V1G",
        latitude=0,
        longitude=0,
        nominal_power=100,
        plugs="1",
        id_owner=admin.id,
        id_pilot=None,
    )
    db.add(generic_charger)
