#!/usr/bin/env python3
"""
csv2iam.py -- bulk-import GridPP users from CSV into INDIGO IAM via SCIM,
and ensure users on the old CA also carry a certificate for the new CA.

Inverse of DIRAC's Core.Security.IAMService reader: it writes exactly the
shape the UsersAndGroups/MultiIAMService sync reads back, so nicknames,
DNs, e-mails and roles round-trip.

Usage:
    python3 csv2iam.py config.ini [--dry-run] [--verbose]

Example config.ini:

    [iam]
    url         = https://iam.gridpp.ac.uk
    client_id   = csv-importer
    client_secret_file = /path/to/secret.txt

    [import]
    csv_file      = users.csv
    managed_group = gridpp

    ; Optional lifetime for accounts created by this importer, in days from
    ; the account creation time. Omit or set to 0 for no membership end time.
    default_membership_lifetime_days = 365

; Every imported user is added to [import] managed_group (created if
; missing). At the start of each run every member of that group is
; DELETED from IAM (account removal, not just ungrouping) and the group
; is emptied, so re-running rebuilds the whole managed userbase from the
; CSV with no risk of duplicate/DN-collision leftovers. The group is the
; record of which accounts the importer owns; users not in it are never
; touched. Extra per-row role groups come from the CSV 'voms_roles'
; column and are auto-created if missing.

    ; CA migration: every user whose certificate issuer matches old_issuer_dn
    ; gets a SECOND certificate added with the same subject DN issued by
    ; new_issuer_dn. Both DNs may be given in slash or comma form.
    [ca_migration]
    old_issuer_dn = /C=UK/O=eScienceCA/OU=Authority/CN=UK e-Science CA 2B
    new_issuer_dn = /C=UK/O=NewCA/OU=Authority/CN=NEW CA DN GOES HERE

CSV format
----------

Matches voms-export-users.py exactly (header row required):

  givenname,familyname,email,username,certificate_subjects,
  certificate_issuers,affiliation,voms_roles,creation_time,
  aup_last_sign_date,user_suspended,aup_expired

  username             : DIRAC nickname (already dirac_name()-derived by
                         the exporter).
  email                : user e-mail.
  certificate_subjects : ';'-separated certificate subject DNs (slash
                         form /DC=../CN=..), one entry per certificate.
  certificate_issuers  : ';'-separated issuer DNs, same order as the
                         subjects (pos i matches subject i). Both are
                         converted to IAM's comma form, and one SCIM
                         certificate is created per subject/issuer pair.
  voms_roles           : ';'-separated role FQANs such as
                         '/gridpp/Role=admin' or '/gridpp/cvmfs/Role=x'.
                         Each maps to membership of the IAM subgroup named
                         after the role part only, 'admin', of the VO group
                         'gridpp' (full name 'gridpp/admin', as seen by the
                         VOMS AA). The VO group and role subgroups are
                         created as subgroups if missing; the 'Role=...' leaf
                         gets the 'voms.role' + 'wlcg.optional-group'
                         labels. The special role 'Role=VO-Admin' does NOT
                         create a subgroup: the user is made an IAM
                         administrator directly (ROLE_ADMIN authority via
                         the IAM admin API).
                         Plain VO membership comes from [import]
                         managed_group.
  user_suspended       : non-AUP suspension only. Rows set to 'true' are
                         ignored entirely. AUP-expired users are imported
                         active; IAM's own AUP gate controls their access.
  givenname,familyname : display-name parts (optional).
  aup_last_sign_date   : ISO-8601 timestamp (e.g. from voms-export-users).
  aup_expired          : 'true'/'false'.
                         If expired is false and the date is valid, record a
                         signature on IAM's current default AUP at that date.
                         This uses PATCH /iam/aup/signature/<accountId> after
                         account creation. A missing date or expired=true
                         leaves AUP state alone; the rest of the user's
                         import still happens. Naive exported dates are UTC;
                         offsets are normalised to UTC. An invalid provided
                         date fails the row before account creation.
  affiliation          : institution sent to IAM's read/write affiliation
                         field in the IndigoUser SCIM extension.
                         creation_time is informational, not pushed into IAM.

  The CSV format is unchanged by lifetime configuration. A positive
  [import] default_membership_lifetime_days sets every newly created
  account's endTime to its creation time plus that many days, through
  PUT /iam/account/<accountId>/endTime. Omit it or set it to 0 to leave
  endTime unset. This is independent of IAM's registration-only lifetime.

Credentials: a client_credentials IAM client with scim:read + scim:write
(+ iam:admin.write -- VOMS role labels, historical AUP signatures and
optional account end times use the IAM admin API, rather than SCIM writes).
Requires: python3-requests (no other non-stdlib deps).
"""

__version__ = "1.0.0"

import argparse
import configparser
import csv
import json
import logging
import re
import sys
from datetime import datetime, timedelta, timezone

import requests

INDIGO_SCHEMA = "urn:indigo-dc:scim:schemas:IndigoUser"
INDIGO_GROUP_SCHEMA = "urn:indigo-dc:scim:schemas:IndigoGroup"

# Group labels that make IAM treat a subgroup as a VOMS role (the same pair
# the IAM dashboard's "make optional" action applies, and what the VOMS AA
# checks when issuing role FQANs). Set on role subgroups after creation via
# the admin API -- SCIM group create silently drops labels.
VOMS_ROLE_GROUP_LABELS = ("voms.role", "wlcg.optional-group")

# The VOMS role that maps to IAM administrators: instead of creating a
# 'VO-Admin' subgroup, users holding 'Role=VO-Admin' are given the
# ROLE_ADMIN account authority directly (IAM admin API, same pair of
# scopes the dashboard uses).
VO_ADMIN_ROLE = "VO-Admin"
USER_ADMIN_AUTHORITY = "ROLE_ADMIN"

# Every SCIM certificate needs a non-empty "label" (stored as the cert
# display name in IAM); it is only shown in the dashboard.
CERT_LABEL = "cert"

LOG = logging.getLogger("csv2iam")

# Optional CA bundle path (file or hash-CA directory) used as the requests
# Session.verify value when set (truthy). False keeps requests' default
# system CA store.
CADIR = False


# --------------------------------------------------------------------------
# DN helpers
# --------------------------------------------------------------------------

def to_comma_dn(dn):
    """Normalise a DN to IAM's native comma-separated form.

    Accepts slash form (/DC=ch/DC=cern/CN=Fred) or comma form
    (CN=Fred,OU=Users,DC=cern,DC=ch). Slash form is reversed.
    """
    dn = (dn or "").strip()
    if not dn:
        return dn
    if dn.startswith("/"):
        parts = [p for p in dn.split("/") if p]
        return ",".join(reversed(parts))
    return dn


# --------------------------------------------------------------------------
# IAM client
# --------------------------------------------------------------------------

class IAMClient(object):
    """Minimal SCIM client against one IAM issuer."""

    def __init__(self, iam_url, client_id, client_secret):
        self.iam_url = iam_url.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._session = requests.Session()
        if CADIR:
            self._session.verify = CADIR
        self._token = None

    def _get_token(self):
        if self._token:
            return self._token
        r = self._session.post(
            "%s/token" % self.iam_url,
            data={"grant_type": "client_credentials",
                  "client_id": self._client_id,
                  "client_secret": self._client_secret,
                  "scope": "scim:read scim:write iam:admin.write"},
            timeout=30)
        if r.status_code != 200:
            raise RuntimeError("token request failed: %s %s"
                               % (r.status_code, r.text[:500]))
        self._token = r.json()["access_token"]
        return self._token

    def _headers(self):
        return {"Authorization": "Bearer %s" % self._get_token(),
                "Content-Type": "application/scim+json",
                "Accept": "application/scim+json"}

    def _admin_headers(self):
        # IAM admin (non-SCIM) API, e.g. group labels; needs iam:admin.write
        return {"Authorization": "Bearer %s" % self._get_token(),
                "Content-Type": "application/json",
                "Accept": "application/json"}

    # -- users ------------------------------------------------------------

    def find_user_by_name(self, user_name):
        r = self._session.get("%s/scim/Users" % self.iam_url,
                              headers=self._headers(),
                              params={"filter": 'userName eq "%s"' % user_name},
                              timeout=30)
        r.raise_for_status()
        res = r.json().get("Resources", [])
        return res[0] if res else None

    def create_user(self, payload):
        r = self._session.post("%s/scim/Users" % self.iam_url,
                               headers=self._headers(),
                               data=json.dumps(payload), timeout=60)
        if r.status_code not in (200, 201):
            raise RuntimeError("create user %s failed: %s %s"
                               % (payload.get("userName"),
                                  r.status_code, r.text[:500]))
        return r.json()

    # -- groups -----------------------------------------------------------

    def list_groups(self, count=200):
        """Yield all groups (paged)."""
        start_index = 1
        while True:
            r = self._session.get("%s/scim/Groups" % self.iam_url,
                                  headers=self._headers(),
                                  params={"startIndex": start_index,
                                          "count": count},
                                  timeout=60)
            r.raise_for_status()
            data = r.json()
            for g in data.get("Resources", []):
                yield g
            start_index += len(data.get("Resources", []))
            if start_index > data.get("totalResults", 0):
                break

    def create_group(self, display_name, parent=None):
        """Create a group; with parent, as a subgroup of that group.

        SCIM group create takes only displayName (+ the IndigoGroup
        extension for the parent). Group names may not contain '/' -- the
        server composes the full '<parent>/<displayName>' name itself.
        """
        indigo = {}
        if parent:
            indigo["parentGroup"] = {"value": parent["id"],
                                     "display": parent["displayName"]}
        payload = {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group",
                               INDIGO_GROUP_SCHEMA],
                   "displayName": display_name,
                   INDIGO_GROUP_SCHEMA: indigo}
        r = self._session.post("%s/scim/Groups" % self.iam_url,
                               headers=self._headers(),
                               data=json.dumps(payload), timeout=60)
        if r.status_code not in (200, 201):
            raise RuntimeError("create group %s failed: %s %s"
                               % (display_name, r.status_code, r.text[:500]))
        return r.json()

    def add_group_labels(self, group, names):
        """Attach labels to a group (IAM admin API -- SCIM create ignores
        labels). Idempotent: the endpoint is a set, not an add."""
        for name in names:
            r = self._session.put(
                "%s/iam/group/%s/labels" % (self.iam_url, group["id"]),
                headers=self._admin_headers(),
                data=json.dumps({"name": name}), timeout=30)
            if r.status_code not in (200, 204):
                raise RuntimeError("add label '%s' to group %s failed: %s %s"
                                   % (name, group["displayName"], r.status_code,
                                      r.text[:500]))

    def set_aup_signature_time(self, user_id, user_name, signature_time):
        """Sign IAM's current default AUP using a historical timestamp.

        IAM exposes aupSignatureTime as read-only in SCIM; only the separate
        admin AUP API creates the corresponding signature record. Calling this
        with an existing signature updates its timestamp. Requires
        iam:admin.write (client_credentials supported by IAM).
        """
        r = self._session.patch(
            "%s/iam/aup/signature/%s" % (self.iam_url, user_id),
            headers=self._admin_headers(),
            data=json.dumps({"signatureTime": signature_time}), timeout=60)
        response_text = r.text[:500]
        if r.status_code != 201:
            raise RuntimeError(
                "set AUP signature for %s failed: %s %s"
                % (user_name, r.status_code, response_text))
        response = r.json()
        if not response.get("signatureTime"):
            raise RuntimeError(
                "set AUP signature for %s returned no signatureTime: %s"
                % (user_name, response_text))
        return response

    def add_user_authority(self, user_id, authority):
        """Attach a Spring Security authority to an account (IAM admin API,
        e.g. ROLE_ADMIN for VO admins). Needs iam:admin.write.

        The controller binds the authority from a FORM parameter (no
        @RequestBody), so the value must be sent urlencoded; a JSON body
        binds nothing and fails validation with 'Authority cannot be an
        empty string'."""
        r = self._session.post(
            "%s/iam/account/%s/authorities" % (self.iam_url, user_id),
            headers={"Authorization": "Bearer %s" % self._get_token(),
                     "Accept": "application/json"},
            data={"authority": authority}, timeout=30)
        if r.status_code not in (200, 201, 204):
            raise RuntimeError("add authority '%s' to account %s failed: %s %s"
                               % (authority, user_id, r.status_code,
                                  r.text[:500]))

    def set_account_end_time(self, user_id, user_name, end_time):
        """Set account membership end time through IAM's lifecycle API.

        SCIM exposes IndigoUser.endTime as read-only, so this must be a
        separate admin call after the SCIM account has been created.
        """
        r = self._session.put(
            "%s/iam/account/%s/endTime" % (self.iam_url, user_id),
            headers=self._admin_headers(),
            data=json.dumps({"endTime": end_time}), timeout=30)
        if r.status_code not in (200, 204):
            raise RuntimeError(
                "set membership end time for %s failed: %s %s"
                % (user_name, r.status_code, r.text[:500]))

    def delete_user(self, user_id, user_name):
        """Delete a user account entirely (SCIM DELETE)."""
        r = self._session.delete("%s/scim/Users/%s" % (self.iam_url, user_id),
                                 headers=self._headers(), timeout=60)
        if r.status_code not in (200, 204):
            raise RuntimeError("delete user %s (%s) failed: %s %s"
                               % (user_name, user_id, r.status_code,
                                  r.text[:500]))

    def replace_group_members(self, group, members):
        """Replace the member list of a group (members=[] empties it)."""
        ops = [{"op": "replace", "path": "members", "value": members}]
        payload = {"schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                   "operations": ops}
        r = self._session.patch("%s/scim/Groups/%s" % (self.iam_url, group["id"]),
                                headers=self._headers(),
                                data=json.dumps(payload), timeout=60)
        if r.status_code not in (200, 204):
            raise RuntimeError("replace members of %s failed: %s %s"
                               % (group["displayName"], r.status_code,
                                  r.text[:500]))

    def add_user_to_group(self, group, user_scim_id, user_name):
        ops = [{"op": "add",
                "path": "members",
                "value": [{"value": user_scim_id, "display": user_name}]}]
        payload = {"schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                   "operations": ops}
        r = self._session.patch("%s/scim/Groups/%s" % (self.iam_url, group["id"]),
                                headers=self._headers(),
                                data=json.dumps(payload), timeout=60)
        if r.status_code not in (200, 204):
            raise RuntimeError("add %s to group %s failed: %s %s"
                               % (user_name, group["displayName"],
                                  r.status_code, r.text[:500]))


# --------------------------------------------------------------------------
# CSV -> SCIM
# --------------------------------------------------------------------------

def csv_row_to_scim(row):
    """Build the SCIM user payload for one voms-export-users CSV row.

    Produces one SCIM certificate per subject/issuer pair in the
    ';'-separated certificate_subjects / certificate_issuers columns
    (first cert primary). The import loop ignores suspended rows before
    calling this function, so imported users are always active.
    """
    user_name = row["username"].strip()
    email = (row.get("email") or "").strip().lower()

    subjects = [to_comma_dn(s) for s in
                (row.get("certificate_subjects") or "").split(";") if s.strip()]
    issuers = [to_comma_dn(i) for i in
               (row.get("certificate_issuers") or "").split(";") if i.strip()]
    if len(issuers) < len(subjects):
        # voms-admin should keep them aligned; be tolerant
        issuers += [""] * (len(subjects) - len(issuers))
    certs = [{"label": CERT_LABEL, "primary": i == 0,
              "subjectDn": s, "issuerDn": issuers[i]}
             for i, s in enumerate(subjects)]

    display = " ".join(p for p in ((row.get("givenname") or "").strip(),
                                   (row.get("familyname") or "").strip()) if p)
    payload = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User",
                    INDIGO_SCHEMA],
        "userName": user_name,
        "active": True,
        "emails": [{"type": "work", "value": email, "primary": True}],
        "name": {"formatted": display or user_name,
                 "givenName": (row.get("givenname") or "").strip()
                              or user_name,
                 "familyName": (row.get("familyname") or "").strip()
                               or user_name},
        INDIGO_SCHEMA: {
            "affiliation": (row.get("affiliation") or "").strip(),
            "certificates": certs,
        },
    }
    return payload


def parse_voms_roles(cell):
    """Map voms-export 'voms_roles' FQANs to (vo, role, subgroup-name) triples.

    A VOMS role FQAN '/gridpp/Role=admin' maps to the IAM subgroup named
    after the role part only -- 'admin' -- under the VO group 'gridpp'
    (full name 'gridpp/admin', as seen by the VOMS AA). Nested FQANs keep
    their container chain: '/gridpp/cvmfs/Role=x' ->
    ('gridpp', 'x', 'cvmfs/x'). The special role 'VO-Admin' is returned as
    is and is handled by the caller as a direct user administration (no
    subgroup). (Plain VO membership comes from [import] managed_group
    instead.)
    """
    roles = []
    for role in (cell or "").split(";"):
        role = role.strip()
        if not role:
            continue
        if not role.startswith("/") or "Role=" not in role:
            LOG.warning("ignoring unrecognised voms_roles entry: %r", role)
            continue
        vo = role.split("/", 2)[1].strip()
        rest = role[len(vo) + 2:].strip()  # strip off '/<vo>/'
        if not vo or not rest:
            LOG.warning("ignoring malformed voms_roles entry: %r", role)
            continue
        m = re.search(r"Role=([^/=]+)$", rest)
        if not m:
            LOG.warning("ignoring malformed voms_roles entry: %r", role)
            continue
        role_name = m.group(1).strip()
        if not role_name:
            LOG.warning("ignoring malformed voms_roles entry: %r", role)
            continue
        if role_name == VO_ADMIN_ROLE:
            # handled by the caller as direct user administration
            roles.append((vo, VO_ADMIN_ROLE, None))
            continue
        # container chain above the Role= part, if any (e.g. 'cvmfs')
        prefix = rest.rsplit("/", 1)[0].strip("/") if "/" in rest else ""
        sub = prefix + "/" + role_name if prefix else role_name
        roles.append((vo, role_name, sub))
    return roles


def ensure_role_subgroup(iam, groups, vo, sub, dry_run):
    """Ensure the role subgroup 'sub' under VO group 'vo' exists; returns the
    leaf group's full displayName ('vo/sub').

    The subgroup is named after the VOMS role part only ('admin', not
    'Role=admin') -- nested FQAN containers form a path above it. SCIM
    group create rejects '/' in the displayName, so each part of the path
    is created as its own subgroup of the previous one (nested FQANs like
    'cvmfs/x' create plain container subgroups first). Only the leaf gets
    the VOMS role labels, which SCIM create silently drops, so they are set
    via the admin API right after creation.
    """
    full = vo
    parent = groups[vo]
    parts = sub.split("/")
    for i, part in enumerate(parts):
        full += "/" + part
        if full in groups:
            parent = groups[full]
            continue
        is_leaf = (i == len(parts) - 1)
        if dry_run:
            LOG.info("[dry-run] would create subgroup '%s' under '%s'%s",
                     full, vo,
                     " and set VOMS role labels" if is_leaf else "")
            parent = {"id": "(dry-run)", "displayName": full, "members": []}
        else:
            parent = iam.create_group(part, parent=parent)
            LOG.info("Created subgroup '%s' under '%s'", full, vo)
            if is_leaf:
                iam.add_group_labels(parent, VOMS_ROLE_GROUP_LABELS)
                LOG.info("Set VOMS role labels (%s) on '%s'",
                         ", ".join(VOMS_ROLE_GROUP_LABELS), full)
        groups[full] = parent
    return full


# --------------------------------------------------------------------------
# CA migration: ensure users on the old CA also hold a new-CA cert
# --------------------------------------------------------------------------

def add_new_ca_cert_to_payload(payload, old_issuer, new_issuer):
    """If the SCIM user payload carries a cert issued by old_issuer but none
    by new_issuer, append a second certificate with the same subject DN but
    the new issuer -- so the user keeps working on the old CA while gaining
    one on the new CA.

    Done on the *create* payload up-front: the IAM SCIM account updater does
    not support patching 'urn:indigo-dc:scim:schemas:IndigoUser.certificates'
    ('path value ... is not currently supported'), and a post-create PATCH
    would fail. Because managed users are rebuilt from the CSV on every run,
    folding the extra cert into the POST /scim/Users create is sufficient.
    Idempotent: a payload already holding a new-CA cert is left untouched.

    :return: True if a new-CA cert was added to the payload
    """
    user_name = payload.get("userName", "?")
    certs = payload.setdefault(INDIGO_SCHEMA, {}).setdefault("certificates", [])
    issuers = [c.get("issuerDn", "") for c in certs]

    if new_issuer in issuers:
        return False
    if old_issuer not in issuers:
        return False

    old_cert = next(c for c in certs if c.get("issuerDn") == old_issuer)
    subject = old_cert.get("subjectDn", "")
    if not subject:
        LOG.warning("%s has old-CA cert with empty subjectDn, skipping new-CA "
                 "cert", user_name)
        return False

    certs.append({"label": CERT_LABEL,
                  "primary": False,
                  "subjectDn": subject,
                  "issuerDn": new_issuer})
    LOG.info("added new-CA cert to %s (subject %s)", user_name, subject)
    return True


# --------------------------------------------------------------------------
# AUP migration
# --------------------------------------------------------------------------

def aup_signature_time_from_row(row):
    """Return a UTC ISO-8601 signature time eligible for import, or None.

    Expired signatures and missing signature dates are left alone. A supplied
    but invalid date is an input error, rather than silently signing a user at
    an unintended time. Naive VOMS/MySQL timestamps are treated as UTC.
    """
    if (row.get("aup_expired") or "").strip().lower() == "true":
        LOG.debug("leaving expired AUP signature for %s alone",
                  row.get("username", "?"))
        return None

    value = (row.get("aup_last_sign_date") or "").strip()
    if not value:
        LOG.debug("leaving empty AUP signature for %s alone",
                  row.get("username", "?"))
        return None

    # voms-export-users emits MySQL's ISO format without a timezone. Also
    # accept RFC 3339 / ISO-8601 offsets, including the usual trailing Z.
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed.utcoffset() is None:
        raise ValueError("AUP signature date has an invalid timezone")
    parsed = parsed.astimezone(timezone.utc)
    return parsed.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --------------------------------------------------------------------------
# Main import loop
# --------------------------------------------------------------------------


def membership_end_time(now, lifetime_days):
    """Return an ISO-8601 UTC end time for a just-created account, or None.

    IAM's registration approval calculates its lifetime from the approval
    instant, rather than VOMS creation_time. Match that convention here:
    this run's creation instant plus the configured number of full days.
    """
    if not lifetime_days:
        return None
    end_time = now + timedelta(days=lifetime_days)
    return end_time.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def default_membership_lifetime_days(cfg):
    """Read and validate the optional account lifetime in days.

    A missing option and zero both preserve the pre-lifetime behaviour.
    Reject invalid/negative values once, before the full-rebuild deletes any
    existing managed accounts.
    """
    try:
        days = cfg.getint("import", "default_membership_lifetime_days",
                          fallback=0)
    except ValueError as e:
        raise ValueError(
            "import.default_membership_lifetime_days must be a whole "
            "number of days") from e
    if days < 0:
        raise ValueError(
            "import.default_membership_lifetime_days must not be negative")
    return days


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version",
                    version=f"%(prog)s {__version__}")
    ap.add_argument("config", help="INI config file")
    ap.add_argument("--dry-run", action="store_true",
                    help="print what would be done; no writes")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s")

    cfg = configparser.ConfigParser()
    if not cfg.read(args.config):
        LOG.error("cannot read config file: %s", args.config)
        sys.exit(2)

    try:
        iam_url = cfg.get("iam", "url")
        client_id = cfg.get("iam", "client_id")
        secret_file = cfg.get("iam", "client_secret_file")
        csv_file = cfg.get("import", "csv_file")
        managed_group_name = cfg.get("import", "managed_group")
        old_issuer = to_comma_dn(cfg.get("ca_migration", "old_issuer_dn"))
        new_issuer = to_comma_dn(cfg.get("ca_migration", "new_issuer_dn"))
        lifetime_days = default_membership_lifetime_days(cfg)
    except (configparser.NoSectionError, configparser.NoOptionError) as e:
        LOG.error("missing config entry: %s", e)
        sys.exit(2)
    except ValueError as e:
        LOG.error("invalid config entry: %s", e)
        sys.exit(2)

    if "GOES HERE" in new_issuer:
        LOG.error("Set ca_migration.new_issuer_dn in %s first", args.config)
        sys.exit(2)

    with open(secret_file) as fh:
        client_secret = fh.read().strip()
    iam = IAMClient(iam_url, client_id, client_secret)

    LOG.info("Fetching groups from IAM...")
    groups = {g["displayName"]: g for g in iam.list_groups()}
    LOG.info("... %d groups found", len(groups))

    # Capture the shared lifetime reference only after the authoritative
    # groups/listing read, avoiding tokens or listing time in the lifetime.
    lifetime_start = (datetime.now(timezone.utc)
                      if lifetime_days > 0 else None)

    ## Resolve (or create) the managed group, then delete all its members
    ## so re-running the importer starts from a clean slate for the
    ## userbase it owns.
    if managed_group_name in groups:
        managed_group = groups[managed_group_name]
    else:
        if args.dry_run:
            LOG.info("[dry-run] would create managed group '%s'",
                     managed_group_name)
            managed_group = {"id": "(dry-run)",
                             "displayName": managed_group_name,
                             "members": []}
        else:
            managed_group = iam.create_group(managed_group_name)
            LOG.info("Created managed group '%s'", managed_group_name)
        groups[managed_group_name] = managed_group

    members = managed_group.get("members", [])
    if members:
        LOG.info("Deleting %d existing managed user(s) from IAM...",
                 len(members))
        for m in members:
            uid = m.get("value")
            uname = m.get("display", uid)
            if args.dry_run:
                LOG.info("[dry-run] would delete user %s", uname)
            else:
                try:
                    iam.delete_user(uid, uname)
                    LOG.debug("deleted user %s (%s)", uname, uid)
                except Exception as e:
                    # Stop rather than risk duplicates against a stale account
                    LOG.error("Could not delete managed user %s: %s -- "
                              "aborting before any import", uname, e)
                    sys.exit(1)
        if not args.dry_run:
            iam.replace_group_members(managed_group, [])
        LOG.info("Managed group '%s' reset", managed_group_name)

    created = failed = skipped_suspended = 0
    aup_counts = {"patched": 0, "failed": 0}
    lifetime_counts = {"patched": 0, "failed": 0}
    ca_counts = {'patched': 0, 'already': 0, 'other-ca': 0,
                 'skipped': 0, 'failed': 0}
    with open(csv_file) as fh:
        for row in csv.DictReader(fh):
            user_name = (row.get("username") or "").strip()
            # Only administrative/other VOMS suspensions skip the whole row.
            # AUP expiry instead goes through its dedicated import logic,
            # even if hand-made/older data carries both flags true.
            suspended = ((row.get("user_suspended") or "").strip().lower()
                         == "true")
            aup_expired = ((row.get("aup_expired") or "").strip().lower()
                           == "true")
            suspended = suspended and not aup_expired
            if suspended:
                # Ignore suspended users before any IAM reads/writes, CA
                # migration, AUP migration or role processing. Existing
                # managed users were
                # already removed by the full rebuild reset above.
                LOG.info("ignoring suspended user %s",
                         user_name or "<no username>")
                skipped_suspended += 1
                continue
            if not user_name:
                LOG.warning("row without userName, skipping: %s", row)
                failed += 1
                continue
            try:
                payload = csv_row_to_scim(row)
                aup_signature_time = aup_signature_time_from_row(row)
            except Exception as e:
                LOG.error("could not build import payload for %s: %s",
                          user_name, e)
                failed += 1
                continue
            if aup_signature_time:
                LOG.debug("will import AUP signature for %s at %s",
                          user_name, aup_signature_time)

            ## CA migration: fold a new-CA cert into the create payload for
            ## any user still on the old CA. Done up-front (not a post-create
            ## PATCH -- the IAM SCIM updater rejects that path).
            if add_new_ca_cert_to_payload(payload, old_issuer, new_issuer):
                ca_counts['patched'] += 1

            ## VOMS roles map to IAM subgroups of the VO group named after
            ## the role part (the leaf carries the voms.role +
            ## wlcg.optional-group labels); make sure the VO group and role
            ## subgroups exist, and collect the full group names this user
            ## should belong to. Role=VO-Admin instead makes the user an
            ## IAM administrator directly (no subgroup).
            wanted_groups = [managed_group_name]
            make_admin = False
            for vo, role, sub in parse_voms_roles(row.get("voms_roles")):
                if role == VO_ADMIN_ROLE:
                    make_admin = True
                    continue
                if vo not in groups:
                    if args.dry_run:
                        LOG.info("[dry-run] would create VO group '%s'", vo)
                        groups[vo] = {"id": "(dry-run)",
                                      "displayName": vo,
                                      "members": []}
                    else:
                        groups[vo] = iam.create_group(vo)
                        LOG.info("Created VO group '%s'", vo)
                wanted_groups.append(ensure_role_subgroup(
                    iam, groups, vo, sub, args.dry_run))
            wanted_groups = list(dict.fromkeys(wanted_groups))  # de-dupe
            ## With managed users deleted at start, a still-existing
            ## account means it is NOT ours (wasn't in the managed group):
            ## importing on top of it would create exactly the duplicates
            ## we're avoiding, so fail the row loudly instead.
            if iam.find_user_by_name(user_name):
                LOG.error("%s already exists outside the managed group; "
                          "refusing to import (delete it first or add it to "
                          "the managed group)", user_name)
                failed += 1
                continue

            if args.dry_run:
                LOG.info("[dry-run] would create %s (groups: %s)%s",
                         user_name, ";".join(wanted_groups) or "-",
                         "; would grant %s" % USER_ADMIN_AUTHORITY
                         if make_admin else "")
                if lifetime_days > 0:
                    LOG.info("[dry-run] would set membership of %s to %d days "
                             "from this run's account creation time", user_name,
                             lifetime_days)
                if aup_signature_time:
                    LOG.info("[dry-run] would sign AUP for %s with historical "
                             "timestamp %s", user_name, aup_signature_time)
                if make_admin:
                    LOG.info("[dry-run] would make %s an IAM administrator",
                             user_name)
                created += 1
                continue

            try:
                resp = iam.create_user(payload)
                created += 1
                scim_id = resp["id"]
                if lifetime_days > 0:
                    try:
                        # SCIM creation ignores endTime; IAM requires this
                        # dedicated admin call. Use the run's reference
                        # instant, like registration approval's clock +
                        # accountLifetimeDays (CSV creation_time is ignored).
                        end_time = membership_end_time(lifetime_start,
                                                       lifetime_days)
                        iam.set_account_end_time(scim_id, user_name, end_time)
                        lifetime_counts["patched"] += 1
                        LOG.info("Set membership end time for %s to %s "
                                 "(%d days)", user_name, end_time,
                                 lifetime_days)
                    except Exception as e:
                        lifetime_counts["failed"] += 1
                        LOG.error("Membership lifetime import for %s failed: %s",
                                  user_name, e)
                for gname in wanted_groups:
                    iam.add_user_to_group(groups[gname], scim_id, user_name)
                if make_admin:
                    iam.add_user_authority(scim_id, USER_ADMIN_AUTHORITY)
                    LOG.info("Made %s an IAM administrator (%s)",
                             user_name, USER_ADMIN_AUTHORITY)
                if aup_signature_time:
                    try:
                        iam.set_aup_signature_time(
                            scim_id, user_name, aup_signature_time)
                        aup_counts["patched"] += 1
                        LOG.info("Signed AUP on behalf of %s using historical "
                                 "VOMS timestamp %s", user_name,
                                 aup_signature_time)
                    except Exception as e:
                        aup_counts["failed"] += 1
                        LOG.error("AUP signature import for %s failed: %s",
                                  user_name, e)
            except Exception as e:
                LOG.error("import of %s failed: %s", user_name, e)
                failed += 1

    LOG.info("Done: %d created, %d failed, %d suspended user(s) ignored",
             created, failed, skipped_suspended)
    LOG.info("CA migration: %d new-CA cert(s) added to create payload(s)",
             ca_counts['patched'])
    LOG.info("AUP migration: %d signature(s) imported, %d failed",
             aup_counts["patched"], aup_counts["failed"])
    if lifetime_days > 0:
        LOG.info("Membership lifetime: %d account end time(s) set, %d failed",
                 lifetime_counts["patched"], lifetime_counts["failed"])
    sys.exit(1 if (failed or ca_counts['failed'] or aup_counts['failed']
                   or lifetime_counts["failed"]) else 0)


if __name__ == "__main__":
    main()
