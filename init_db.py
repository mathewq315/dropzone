"""Create or reset the DropZone tables and seed data from schema.sql.

WARNING: this deletes all existing drops and orders. Run it once to set up the
database, and again before each oversell test to restore the 50 units.

On an app server (through Session Manager):
    sudo bash -c 'set -a; . /etc/dropzone.env; set +a; cd /opt/dropzone && venv/bin/python init_db.py'
"""
from pathlib import Path

import db


def main():
    sql = (Path(__file__).parent / "schema.sql").read_text()
    with db.connect() as conn:
        conn.execute(sql)
        drops = conn.execute("SELECT id, name, units_remaining, total_units FROM drops ORDER BY id").fetchall()
    print(f"Schema loaded into {db.DB_NAME} on {db.DB_HOST}.")
    for d in drops:
        print(f"  drop {d['id']}: {d['name']} ({d['units_remaining']} of {d['total_units']} units)")


if __name__ == "__main__":
    main()
