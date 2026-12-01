#!/usr/bin/env python3
"""Export voms-admin users to CSV.

Connection: read_default_file=~/.my.cnf ([mysql] group), localhost only.
DB name is a CLI argument. One row per user with >=1 certificate.
"""

__version__ = "1.0.0"

import argparse
import csv
import re
import sys

import MySQLdb

SQL = """
SELECT
  u.name        AS givenname,
  u.surname     AS familyname,
  u.email_address AS email,
  u.creation_time,
  (SELECT GROUP_CONCAT(c.subject_string ORDER BY c.id SEPARATOR ';')
     FROM certificate c WHERE c.usr_id = u.userid) AS certificate_subjects,
  (SELECT GROUP_CONCAT(ca.subject_string ORDER BY c.id SEPARATOR ';')
     FROM certificate c JOIN ca ON c.ca_id = ca.cid
    WHERE c.usr_id = u.userid) AS certificate_issuers,
  u.institution AS affiliation,
  (SELECT GROUP_CONCAT(CONCAT(g.dn, '/Role=', r.role) ORDER BY g.dn, r.role
                       SEPARATOR ';')
     FROM m mm JOIN groups g ON mm.gid = g.gid JOIN roles r ON mm.rid = r.rid
    WHERE mm.userid = u.userid AND mm.rid IS NOT NULL) AS voms_roles,
  (SELECT c1.subject_string FROM certificate c1
    WHERE c1.usr_id = u.userid
    ORDER BY c1.creation_time DESC, c1.id DESC LIMIT 1) AS primary_dn,
  (SELECT MAX(ar.last_acceptance_date)
     FROM aup_acc_record ar WHERE ar.usr_id = u.userid) AS aup_last_sign_date,
  (IFNULL(u.suspended, 0) = 1 AND
   (u.suspension_reason_code IS NULL OR
    u.suspension_reason_code <> 'FAILED_TO_SIGN_AUP')) AS suspended,
  (IFNULL(u.suspended, 0) = 1 AND
   u.suspension_reason_code = 'FAILED_TO_SIGN_AUP') AS aup_expired
FROM usr u
WHERE EXISTS (SELECT 1 FROM certificate c WHERE c.usr_id = u.userid)
ORDER BY u.surname, u.name
"""

COLUMNS = [
    "givenname", "familyname", "email", "username",
    "certificate_subjects", "certificate_issuers", "affiliation", "voms_roles",
    "creation_time", "aup_last_sign_date", "user_suspended", "aup_expired",
]


_CN_RE = re.compile(r"/CN=(?P<cn>[^/]*)")
_CN_SANITISE = re.compile(r"[^a-z._ ]")
_CN_MULTISPACE = re.compile(r" +")


def username_from_dn(dn):
    # GridPPDIRAC dirac_name(): last CN, lowercased, chars outside [a-z._ ]
    # dropped, spaces collapsed to dots. SQL chooses the newest certificate
    # (by creation_time, then ID) for this conversion.
    cms = _CN_RE.findall(dn)
    if not cms:
        return ""
    sanitised = _CN_SANITISE.sub("", cms[-1].lower()).strip()
    return _CN_MULTISPACE.sub(".", sanitised)


def iso(value):
    return value.isoformat() if value is not None else ""


def b(value):
    return "true" if value else "false"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", action="version",
                    version=f"%(prog)s {__version__}")
    ap.add_argument("database", help="voms-admin MySQL database name")
    ap.add_argument("--my-cnf", default="~/.my.cnf",
                    help="option file with [mysql] user/password (default: ~/.my.cnf)")
    args = ap.parse_args()

    try:
        db = MySQLdb.connect(
            read_default_file=args.my_cnf,
            read_default_group="mysql",
            db=args.database,
            charset="utf8mb4",
        )
    except MySQLdb.Error as e:
        sys.stderr.write(f"db connect failed: {e}\n")
        return 1

    try:
        cur = db.cursor()
        cur.execute(SQL)
        out = csv.writer(sys.stdout, lineterminator="\n")
        out.writerow(COLUMNS)
        for row in cur:
            (givenname, familyname, email, creation_time, subjects, issuers,
             affiliation, voms_roles, primary_dn,
             aup_last_sign, suspended, aup_expired) = row
            out.writerow([
                givenname or "",
                familyname or "",
                email or "",
                username_from_dn(primary_dn or ""),
                subjects or "",
                issuers or "",
                affiliation or "",
                voms_roles or "",
                iso(creation_time),
                iso(aup_last_sign),
                b(suspended),
                b(aup_expired),
            ])
    except MySQLdb.Error as e:
        sys.stderr.write(f"query failed: {e}\n")
        return 1
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
