import csv
import json
from datetime import datetime
from psycopg2.extras import RealDictCursor

from connect import get_connection
from config import DEFAULT_PAGE_SIZE, CSV_FILE, JSON_FILE


SORT_SQL = {
    "name": "c.name ASC",
    "birthday": "c.birthday ASC NULLS LAST, c.name ASC",
    "date": "c.created_at DESC"
}


def execute_sql_file(filename):
    with open(filename, "r", encoding="utf-8") as file:
        sql_script = file.read()

    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(sql_script)
        conn.commit()
        print(f"{filename} executed successfully.")
    except Exception as e:
        conn.rollback()
        print(f"Error in {filename}: {e}")
    finally:
        cur.close()
        conn.close()


def initialize_database():
    execute_sql_file("schema.sql")
    execute_sql_file("procedures.sql")


def parse_date(value):
    if value is None:
        return None

    value = str(value).strip()
    if value == "":
        return None

    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("Birthday must be in YYYY-MM-DD format")


def normalize_phone_type(phone_type):
    phone_type = phone_type.strip().lower()
    if phone_type not in ("home", "work", "mobile"):
        raise ValueError("Phone type must be home, work, or mobile")
    return phone_type


def get_or_create_group_id(conn, group_name):
    group_name = (group_name or "Other").strip()
    if group_name == "":
        group_name = "Other"

    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO groups(name) VALUES(%s) ON CONFLICT (name) DO NOTHING;",
            (group_name,)
        )
        cur.execute("SELECT id FROM groups WHERE name = %s;", (group_name,))
        row = cur.fetchone()
        return row[0]


def contact_exists(conn, name):
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM contacts WHERE name = %s;", (name,))
        row = cur.fetchone()
        return row[0] if row else None


def upsert_extended_contact(conn, record, overwrite=False):
    name = record["name"].strip()
    email = record.get("email")
    birthday = record.get("birthday")
    group_name = record.get("group", "Other")
    phones = record.get("phones", [])

    group_id = get_or_create_group_id(conn, group_name)
    contact_id = contact_exists(conn, name)

    with conn.cursor() as cur:
        if contact_id is None:
            cur.execute(
                """
                INSERT INTO contacts(name, email, birthday, group_id)
                VALUES(%s, %s, %s, %s)
                RETURNING id;
                """,
                (name, email, birthday, group_id)
            )
            contact_id = cur.fetchone()[0]

        else:
            if not overwrite:
                return "skipped"

            cur.execute(
                """
                UPDATE contacts
                SET email = %s,
                    birthday = %s,
                    group_id = %s
                WHERE id = %s;
                """,
                (email, birthday, group_id, contact_id)
            )

            cur.execute("DELETE FROM phones WHERE contact_id = %s;", (contact_id,))

        for item in phones:
            phone = item["phone"].strip()
            phone_type = normalize_phone_type(item["type"])

            if phone != "":
                cur.execute(
                    """
                    INSERT INTO phones(contact_id, phone, type)
                    VALUES(%s, %s, %s)
                    ON CONFLICT (contact_id, phone) DO NOTHING;
                    """,
                    (contact_id, phone, phone_type)
                )

    return "saved"


def get_contacts(sort_by="name", group_filter=None, email_search=None, limit=None, offset=None):
    order_sql = SORT_SQL.get(sort_by, SORT_SQL["name"])

    query = f"""
        SELECT
            c.id,
            c.name,
            c.email,
            c.birthday,
            c.created_at,
            COALESCE(g.name, 'Other') AS group_name,
            COALESCE(STRING_AGG(DISTINCT (p.phone || ' [' || p.type || ']'), ', '), '') AS phones
        FROM contacts c
        LEFT JOIN groups g ON c.group_id = g.id
        LEFT JOIN phones p ON p.contact_id = c.id
        WHERE (%s IS NULL OR g.name ILIKE %s)
          AND (%s IS NULL OR COALESCE(c.email, '') ILIKE %s)
        GROUP BY c.id, c.name, c.email, c.birthday, c.created_at, g.name
        ORDER BY {order_sql}
    """

    params = [
        group_filter,
        f"%{group_filter}%" if group_filter else None,
        email_search,
        f"%{email_search}%" if email_search else None
    ]

    if limit is not None:
        query += " LIMIT %s"
        params.append(limit)

    if offset is not None:
        query += " OFFSET %s"
        params.append(offset)

    conn = get_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, params)
            return cur.fetchall()
    finally:
        conn.close()


def print_contacts(rows):
    if not rows:
        print("No contacts found.")
        return

    print("-" * 90)
    for i, row in enumerate(rows, start=1):
        birthday = row["birthday"].strftime("%Y-%m-%d") if row["birthday"] else "-"
        created_at = row["created_at"].strftime("%Y-%m-%d %H:%M") if row["created_at"] else "-"
        print(f"{i}. Name      : {row['name']}")
        print(f"   Email     : {row['email'] or '-'}")
        print(f"   Birthday  : {birthday}")
        print(f"   Group     : {row['group_name']}")
        print(f"   Phones    : {row['phones'] or '-'}")
        print(f"   Date added: {created_at}")
        print("-" * 90)


def add_contact_console():
    try:
        name = input("Name: ").strip()
        if name == "":
            print("Name cannot be empty.")
            return

        email = input("Email: ").strip() or None
        birthday_raw = input("Birthday (YYYY-MM-DD or empty): ").strip()
        birthday = parse_date(birthday_raw) if birthday_raw else None
        group_name = input("Group (Family/Work/Friend/Other): ").strip() or "Other"

        phones = []
        while True:
            phone = input("Phone (leave empty to stop adding phones): ").strip()
            if phone == "":
                break

            phone_type = input("Phone type (home/work/mobile): ").strip().lower()
            phone_type = normalize_phone_type(phone_type)
            phones.append({"phone": phone, "type": phone_type})

        if not phones:
            print("At least one phone is recommended.")

        record = {
            "name": name,
            "email": email,
            "birthday": birthday,
            "group": group_name,
            "phones": phones
        }

        conn = get_connection()
        try:
            exists = contact_exists(conn, name)
            overwrite = False

            if exists is not None:
                answer = input("Contact already exists. Overwrite? (y/n): ").strip().lower()
                overwrite = (answer == "y")

            result = upsert_extended_contact(conn, record, overwrite=overwrite)
            conn.commit()
            print("Result:", result)
        except Exception as e:
            conn.rollback()
            print("Error:", e)
        finally:
            conn.close()

    except Exception as e:
        print("Error:", e)


def import_csv_extended(filename=CSV_FILE):
    try:
        overwrite_answer = input("Overwrite existing contacts from CSV? (y/n): ").strip().lower()
        overwrite_existing = overwrite_answer == "y"

        grouped = {}

        with open(filename, "r", encoding="utf-8") as file:
            reader = csv.DictReader(file)

            for row in reader:
                name = row.get("name", "").strip()
                if name == "":
                    continue

                if name not in grouped:
                    grouped[name] = {
                        "name": name,
                        "email": row.get("email", "").strip() or None,
                        "birthday": parse_date(row.get("birthday", "").strip()) if row.get("birthday", "").strip() else None,
                        "group": row.get("group", "").strip() or "Other",
                        "phones": []
                    }

                phone = row.get("phone", "").strip()
                phone_type = row.get("phone_type", "").strip().lower()

                if phone != "":
                    grouped[name]["phones"].append({
                        "phone": phone,
                        "type": normalize_phone_type(phone_type)
                    })

        conn = get_connection()
        try:
            for record in grouped.values():
                upsert_extended_contact(conn, record, overwrite=overwrite_existing)
            conn.commit()
            print("CSV import completed.")
        except Exception as e:
            conn.rollback()
            print("CSV import error:", e)
        finally:
            conn.close()

    except FileNotFoundError:
        print(f"File not found: {filename}")
    except Exception as e:
        print("Error:", e)


def export_to_json(filename=JSON_FILE):
    conn = get_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT
                    c.id,
                    c.name,
                    c.email,
                    c.birthday,
                    c.created_at,
                    COALESCE(g.name, 'Other') AS group_name
                FROM contacts c
                LEFT JOIN groups g ON c.group_id = g.id
                ORDER BY c.name;
            """)
            contacts = cur.fetchall()

            result = []
            for c in contacts:
                cur.execute("""
                    SELECT phone, type
                    FROM phones
                    WHERE contact_id = %s
                    ORDER BY type, phone;
                """, (c["id"],))
                phones = cur.fetchall()

                result.append({
                    "name": c["name"],
                    "email": c["email"],
                    "birthday": c["birthday"].strftime("%Y-%m-%d") if c["birthday"] else None,
                    "group": c["group_name"],
                    "phones": [
                        {"phone": p["phone"], "type": p["type"]}
                        for p in phones
                    ]
                })

        with open(filename, "w", encoding="utf-8") as file:
            json.dump(result, file, indent=4, ensure_ascii=False)

        print(f"Exported to {filename}")
    except Exception as e:
        print("Export error:", e)
    finally:
        conn.close()


def import_from_json(filename=JSON_FILE):
    try:
        with open(filename, "r", encoding="utf-8") as file:
            data = json.load(file)

        conn = get_connection()
        try:
            for item in data:
                name = item["name"].strip()
                email = item.get("email")
                birthday = parse_date(item["birthday"]) if item.get("birthday") else None
                group_name = item.get("group", "Other")
                phones = item.get("phones", [])

                normalized_phones = []
                for p in phones:
                    normalized_phones.append({
                        "phone": p["phone"].strip(),
                        "type": normalize_phone_type(p["type"])
                    })

                record = {
                    "name": name,
                    "email": email,
                    "birthday": birthday,
                    "group": group_name,
                    "phones": normalized_phones
                }

                exists = contact_exists(conn, name)
                overwrite = False

                if exists is not None:
                    answer = input(f"Duplicate contact '{name}'. Skip or overwrite? (s/o): ").strip().lower()
                    if answer == "s":
                        continue
                    overwrite = (answer == "o")

                upsert_extended_contact(conn, record, overwrite=overwrite)

            conn.commit()
            print("JSON import completed.")
        except Exception as e:
            conn.rollback()
            print("JSON import error:", e)
        finally:
            conn.close()

    except FileNotFoundError:
        print(f"File not found: {filename}")
    except Exception as e:
        print("Error:", e)


def filter_by_group_console():
    group_name = input("Enter group name: ").strip()
    rows = get_contacts(group_filter=group_name)
    print_contacts(rows)


def search_by_email_console():
    query = input("Enter part of email: ").strip()
    rows = get_contacts(email_search=query)
    print_contacts(rows)


def sort_contacts_console():
    sort_by = input("Sort by (name/birthday/date): ").strip().lower()
    rows = get_contacts(sort_by=sort_by)
    print_contacts(rows)


def paginated_navigation_console():
    sort_by = input("Sort by (name/birthday/date): ").strip().lower() or "name"
    page_size = DEFAULT_PAGE_SIZE
    page = 0

    while True:
        rows = get_contacts(sort_by=sort_by, limit=page_size, offset=page * page_size)

        print(f"\n--- Page {page + 1} ---")
        print_contacts(rows)

        cmd = input("next / prev / quit: ").strip().lower()
        if cmd == "next":
            if len(rows) == page_size:
                page += 1
            else:
                print("No next page.")
        elif cmd == "prev":
            if page > 0:
                page -= 1
            else:
                print("Already at first page.")
        elif cmd == "quit":
            break
        else:
            print("Unknown command.")


def advanced_search_console():
    query = input("Enter search text: ").strip()

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM search_contacts(%s);", (query,))
            rows = cur.fetchall()

            if not rows:
                print("No contacts found.")
                return

            print("-" * 90)
            for i, row in enumerate(rows, start=1):
                contact_name, email, birthday, group_name, phones, created_at = row
                birthday_text = birthday.strftime("%Y-%m-%d") if birthday else "-"
                created_text = created_at.strftime("%Y-%m-%d %H:%M") if created_at else "-"
                print(f"{i}. Name      : {contact_name}")
                print(f"   Email     : {email or '-'}")
                print(f"   Birthday  : {birthday_text}")
                print(f"   Group     : {group_name}")
                print(f"   Phones    : {phones or '-'}")
                print(f"   Date added: {created_text}")
                print("-" * 90)

    except Exception as e:
        print("Search error:", e)
    finally:
        conn.close()


def add_phone_console():
    name = input("Contact name: ").strip()
    phone = input("New phone: ").strip()
    phone_type = input("Phone type (home/work/mobile): ").strip().lower()

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("CALL add_phone(%s, %s, %s);", (name, phone, phone_type))
        conn.commit()
        print("Phone added.")
    except Exception as e:
        conn.rollback()
        print("Procedure error:", e)
    finally:
        conn.close()


def move_to_group_console():
    name = input("Contact name: ").strip()
    group_name = input("New group name: ").strip()

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("CALL move_to_group(%s, %s);", (name, group_name))
        conn.commit()
        print("Contact moved to group.")
    except Exception as e:
        conn.rollback()
        print("Procedure error:", e)
    finally:
        conn.close()


def show_all_contacts():
    rows = get_contacts(sort_by="name")
    print_contacts(rows)


def menu():
    while True:
        print("\nTSIS 1 - Extended PhoneBook")
        print("1. Initialize schema and procedures")
        print("2. Add contact from console")
        print("3. Import extended CSV")
        print("4. Export contacts to JSON")
        print("5. Import contacts from JSON")
        print("6. Show all contacts")
        print("7. Filter by group")
        print("8. Search by email")
        print("9. Sort contacts")
        print("10. Paginated navigation")
        print("11. Advanced search (function search_contacts)")
        print("12. Add phone (procedure add_phone)")
        print("13. Move contact to group (procedure move_to_group)")
        print("0. Exit")

        choice = input("Choose option: ").strip()

        if choice == "1":
            initialize_database()
        elif choice == "2":
            add_contact_console()
        elif choice == "3":
            import_csv_extended()
        elif choice == "4":
            export_to_json()
        elif choice == "5":
            import_from_json()
        elif choice == "6":
            show_all_contacts()
        elif choice == "7":
            filter_by_group_console()
        elif choice == "8":
            search_by_email_console()
        elif choice == "9":
            sort_contacts_console()
        elif choice == "10":
            paginated_navigation_console()
        elif choice == "11":
            advanced_search_console()
        elif choice == "12":
            add_phone_console()
        elif choice == "13":
            move_to_group_console()
        elif choice == "0":
            print("Goodbye.")
            break
        else:
            print("Invalid option.")


if __name__ == "__main__":
    menu()