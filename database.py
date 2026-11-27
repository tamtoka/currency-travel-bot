from contextlib import contextmanager
from decimal import Decimal
import sqlite3


class Database:
    def __init__(self, path):
        self.path = path
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS trips (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    origin TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    home TEXT NOT NULL,
                    local TEXT NOT NULL,
                    rate TEXT NOT NULL,
                    balance TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS trips_by_user ON trips(user_id, id);
                CREATE TABLE IF NOT EXISTS active_trips (
                    user_id INTEGER PRIMARY KEY,
                    trip_id INTEGER NOT NULL REFERENCES trips(id)
                );
                CREATE TABLE IF NOT EXISTS expenses (
                    id INTEGER PRIMARY KEY,
                    trip_id INTEGER NOT NULL REFERENCES trips(id),
                    event TEXT NOT NULL UNIQUE,
                    amount TEXT NOT NULL,
                    home_amount TEXT NOT NULL,
                    category TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS expenses_by_trip ON expenses(trip_id, id);
            """)

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def _activate(db, user_id, trip_id):
        db.execute("""
            INSERT INTO active_trips VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET trip_id = excluded.trip_id
        """, (user_id, trip_id))

    def create_trip(self, user_id, origin, destination, home, local, rate, balance):
        with self.connection(write=True) as db:
            cursor = db.execute("""
                INSERT INTO trips (user_id, origin, destination, home, local, rate, balance)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (user_id, origin, destination, home, local, str(rate), str(balance)))
            self._activate(db, user_id, cursor.lastrowid)

    def active(self, user_id):
        with self.connection() as db:
            return db.execute("""
                SELECT trips.* FROM trips
                JOIN active_trips ON trips.id = active_trips.trip_id
                WHERE active_trips.user_id = ? AND trips.user_id = active_trips.user_id
            """, (user_id,)).fetchone()

    def trips(self, user_id, offset, limit):
        with self.connection() as db:
            return db.execute("""
                SELECT * FROM trips WHERE user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?
            """, (user_id, limit, offset)).fetchall()

    def switch(self, user_id, trip_id):
        with self.connection(write=True) as db:
            trip = db.execute("SELECT id FROM trips WHERE id = ? AND user_id = ?",
                              (trip_id, user_id)).fetchone()
            if trip:
                self._activate(db, user_id, trip_id)
            return trip is not None

    def change_rate(self, user_id, trip_id, rate):
        with self.connection() as db:
            db.execute("UPDATE trips SET rate = ? WHERE id = ? AND user_id = ?",
                       (str(rate), trip_id, user_id))

    def expense(self, user_id, trip_id, event, amount, home_amount, category):
        with self.connection(write=True) as db:
            trip = db.execute("SELECT balance FROM trips WHERE id = ? AND user_id = ?",
                              (trip_id, user_id)).fetchone()
            if trip is None:
                return False
            cursor = db.execute("""
                INSERT INTO expenses (trip_id, event, amount, home_amount, category)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(event) DO NOTHING
            """, (trip_id, event, str(amount), str(home_amount), category))
            if cursor.rowcount == 0:
                return False
            balance = Decimal(trip["balance"]) - amount
            db.execute("UPDATE trips SET balance = ? WHERE id = ?", (str(balance), trip_id))
            return True

    def history(self, user_id, trip_id, offset, limit):
        with self.connection() as db:
            return db.execute("""
                SELECT expenses.* FROM expenses JOIN trips ON trips.id = expenses.trip_id
                WHERE trips.user_id = ? AND trips.id = ?
                ORDER BY expenses.id DESC LIMIT ? OFFSET ?
            """, (user_id, trip_id, limit, offset)).fetchall()
