"""Excel & CSV Bulk Importers for Doctors and Facilities."""
import os
import io
import re
import csv
import uuid
import zipfile
import difflib
import xml.etree.ElementTree as ET
from decimal import Decimal
from django.db import transaction
from django.db.models import Prefetch, Q
from django.conf import settings
from django.contrib.auth.hashers import get_hasher, make_password, PBKDF2PasswordHasher
from django.http import HttpResponse, FileResponse
from rest_framework import views, status, permissions
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.exceptions import ValidationError, PermissionDenied

from apps.accounts.permissions import IsPlatformAdmin, IsFacilityAdmin
from apps.accounts.models import User, UserRole
from apps.facilities.models import Hospital, Clinic, FacilityStatus
from apps.facilities.facility_views import get_facility_for_user
from apps.doctors.models import Doctor, DoctorSchedule
from apps.audit.utils import log_audit_event
from apps.importers.storage_service import list_all_photos
from apps.importers.photo_matcher import PhotoMatchIndex, FacilityPhotoMatchIndex


def parse_xlsx_cells(content_bytes):
    """Zero-dependency parser for .xlsx XML cells supporting multiple sheets and inlineStr."""
    with zipfile.ZipFile(io.BytesIO(content_bytes)) as z:
        shared_strings = []
        if 'xl/sharedStrings.xml' in z.namelist():
            sroot = ET.fromstring(z.read('xl/sharedStrings.xml'))
            shared_strings = [
                ''.join(elem.itertext())
                for elem in sroot.findall('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}si')
            ]

        sheet_path = None
        if 'xl/workbook.xml' in z.namelist() and 'xl/_rels/workbook.xml.rels' in z.namelist():
            wb_root = ET.fromstring(z.read('xl/workbook.xml'))
            rels_root = ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
            r_map = {
                r.get('Id'): r.get('Target')
                for r in rels_root.findall('{http://schemas.openxmlformats.org/package/2006/relationships}Relationship')
            }
            for s in wb_root.findall('.//{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheet'):
                s_name = s.get('name', '')
                r_id = s.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
                target = r_map.get(r_id, '').lstrip('/')
                full_path = target if target.startswith('xl/') else 'xl/' + target
                # Prefer 'Upload' sheet if present in official templates
                if s_name.strip().lower() == 'upload' and full_path in z.namelist():
                    sheet_path = full_path
                    break

        if not sheet_path:
            for possible in ['xl/worksheets/sheet3.xml', 'xl/worksheets/sheet1.xml']:
                if possible in z.namelist():
                    sheet_path = possible
                    break
        if not sheet_path:
            ws_candidates = [n for n in z.namelist() if n.startswith('xl/worksheets/sheet')]
            sheet_path = ws_candidates[0] if ws_candidates else 'xl/worksheets/sheet1.xml'

        root = ET.fromstring(z.read(sheet_path))

        rows = {}
        for c in root.findall('.//{http://schemas.openxmlformats.org/spreadsheetml/2006/main}c'):
            cell_ref = c.get('r')
            if not cell_ref:
                continue
            m = re.match(r'([A-Z]+)([0-9]+)', cell_ref)
            if not m:
                continue
            col_letters, row_num = m.groups()
            row_idx = int(row_num)
            col_idx = 0
            for char in col_letters:
                col_idx = col_idx * 26 + (ord(char) - ord('A') + 1)
            col_idx -= 1
            v = c.find('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}v')
            is_elem = c.find('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}is')
            t = c.get('t')
            val = ''
            if is_elem is not None:
                val = ''.join(is_elem.itertext())
            elif v is not None and v.text is not None:
                if t == 's':
                    val = shared_strings[int(v.text)] if int(v.text) < len(shared_strings) else ''
                else:
                    val = v.text
            if row_idx not in rows:
                rows[row_idx] = {}
            rows[row_idx][col_idx] = val.strip()

        max_row = max(rows.keys()) if rows else 0
        matrix = []
        for r in range(1, max_row + 1):
            if r in rows:
                max_col = max(rows[r].keys()) if rows[r] else 0
                r_cells = [rows[r].get(c, '') for c in range(max_col + 1)]
                matrix.append(r_cells)
            else:
                matrix.append([])
        return matrix


def parse_csv_cells(content_bytes):
    """Parse CSV content bytes with UTF-8 / UTF-8-sig."""
    decoded = content_bytes.decode('utf-8-sig', errors='replace')
    reader = csv.reader(io.StringIO(decoded))
    return [row for row in reader]


def normalize_key(k):
    return re.sub(r'[^a-z0-9]', '', str(k).lower())


def extract_records(matrix):
    """Detect orientation (transposed vs standard table) and extract records as list of dicts."""
    clean_matrix = []
    for row in matrix:
        while row and not row[0]:
            row = row[1:]
        if any(row):
            clean_matrix.append(row)
    if not clean_matrix:
        return []

    first_col = [row[0] for row in clean_matrix if row]
    norm_first_col = [normalize_key(x) for x in first_col]

    doctor_signals = {
        'hospitalname', 'hospitalclinicaffiliation', 'firstname', 'lastname',
        'speciality', 'specialty', 'department', 'displaytitlefullnameenglish'
    }
    hospital_signals = {
        'hospitalname', 'facilityname', 'facilitynameenglish', 'country',
        'emiratesprovince', 'emirate', 'area', 'facilitytype'
    }

    is_transposed = len(set(norm_first_col) & (doctor_signals | hospital_signals)) >= 2

    records = []
    if is_transposed:
        max_cols = max(len(row) for row in clean_matrix)
        for c in range(1, max_cols):
            rec = {}
            has_val = False
            for row in clean_matrix:
                header = row[0]
                val = row[c] if c < len(row) else ''
                if val:
                    has_val = True
                rec[normalize_key(header)] = val
            if has_val:
                records.append(rec)
    else:
        headers = [normalize_key(h) for h in clean_matrix[0]]
        for row in clean_matrix[1:]:
            rec = {}
            has_val = False
            for idx, h in enumerate(headers):
                val = row[idx] if idx < len(row) else ''
                if val:
                    has_val = True
                rec[h] = val
            if has_val:
                records.append(rec)

    # Filter out pure template guidance/notes columns
    filtered = []
    for r in records:
        f_name = r.get('firstname', '').lower()
        if f_name in ['entry manual', 'manual', 'notes', 'example notes']:
            continue
        h_name = (
            r.get('hospitalname', '')
            or r.get('facilitynameenglish', '')
            or r.get('facilityname', '')
        ).lower()
        if h_name in ['entry manual', 'manual', 'notes']:
            continue
        filtered.append(r)
    return filtered


GENERIC_EMAIL_PREFIXES = {
    'info', 'contact', 'admin', 'support', 'help', 'reception',
    'enquiry', 'enquiries', 'frontdesk', 'care', 'customercare',
    'appointments', 'appointment',
}
IGNORED_NAME_TOKENS = {'dr', 'dr.', 'mr', 'mr.', 'ms', 'ms.', 'mrs', 'mrs.', 'prof', 'prof.'}
IGNORED_FNAME_TOKENS = {'doctor', 'doctors', 'hospital', 'hospitals', 'bulk', 'import', 'template', 'copy', 'final', 'sheet', 'data', 'xlsx', 'csv'}


def _normalize_whitespace(value):
    return re.sub(r'\s+', ' ', (value or '')).strip()


def _hash_bulk_password(raw_password, cache):
    """Hash passwords quickly for bulk provisioning; Django auto-upgrades iteration count on login."""
    if raw_password in cache:
        return cache[raw_password]
    hasher = get_hasher()
    if isinstance(hasher, PBKDF2PasswordHasher):
        encoded = hasher.encode(raw_password, hasher.salt(), iterations=min(30000, hasher.iterations))
    else:
        encoded = make_password(raw_password)
    cache[raw_password] = encoded
    return encoded


def _names_likely_same_doctor(name_a, name_b):
    """Check if two doctor names share at least 2 meaningful name tokens (avoiding false first-name-only email matches)."""
    tokens_a = {t.strip('.') for t in _normalize_whitespace(name_a).lower().split() if t.lower() not in IGNORED_NAME_TOKENS and len(t.strip('.')) >= 2}
    tokens_b = {t.strip('.') for t in _normalize_whitespace(name_b).lower().split() if t.lower() not in IGNORED_NAME_TOKENS and len(t.strip('.')) >= 2}
    if not tokens_a or not tokens_b:
        return _normalize_whitespace(name_a).lower() == _normalize_whitespace(name_b).lower()
    if len(tokens_a) == 1 or len(tokens_b) == 1:
        return tokens_a == tokens_b
    return len(tokens_a & tokens_b) >= 2


def _score_facility_match(query_text, facility):
    """Score how closely query_text matches a facility's name + area + location."""
    q = _normalize_whitespace(query_text).lower()
    if not q:
        return 0.0
    fac_name = _normalize_whitespace(getattr(facility, 'name', '')).lower()
    fac_area = _normalize_whitespace(re.sub(r'\([^)]*\)', '', getattr(facility, 'area', '') or '')).lower()
    fac_loc = _normalize_whitespace(getattr(facility, 'location', '')).lower()
    if not fac_name:
        return 0.0

    # Must match facility name either by exact equality or substring containment
    if q == fac_name:
        base_score = 2.0
    elif fac_name in q:
        base_score = 1.0 + (len(fac_name) / max(len(q), 1))
    elif q in fac_name:
        base_score = 1.0 + (len(q) / max(len(fac_name), 1))
    else:
        return 0.0

    # Disambiguate branches sharing the same name (e.g. multiple 'ASTER HOSPITAL' branches) using area/location
    remainder = _normalize_whitespace(q.replace(fac_name, '')).strip()
    area_tokens = [t for t in re.split(r'[\s,\-]+', f"{fac_area} {fac_loc}") if len(t) >= 3 and t not in {'dubai', 'sharjah', 'abu', 'dhabi', 'ajman', 'ras', 'alkhaimah', 'fujairah', 'umm', 'quwain', 'uae'}]
    best_area_sim = 0.0
    if remainder and area_tokens:
        rem_tokens = [t for t in re.split(r'[\s,\-]+', remainder) if len(t) >= 3]
        for rt in rem_tokens:
            for at in area_tokens:
                if rt == at:
                    best_area_sim = max(best_area_sim, 1.0)
                else:
                    sim = difflib.SequenceMatcher(None, rt, at).ratio()
                    best_area_sim = max(best_area_sim, sim)
    return base_score + best_area_sim


def _match_facility(hosp_name, fname, all_hospitals, all_clinics):
    """Resolve Hospital or Clinic instance cleanly across multi-branch facilities sharing the same name."""
    facility_hospital = None
    facility_clinic = None

    if hosp_name and not hosp_name.lower().startswith('independent'):
        clean_hosp = _normalize_whitespace(hosp_name.split('(')[0].split('—')[0].split('-')[0]).lower()
        best_h_score = 0.0
        for h in all_hospitals:
            sc = _score_facility_match(clean_hosp, h)
            if sc > best_h_score:
                best_h_score = sc
                facility_hospital = h

        if not facility_hospital:
            best_c_score = 0.0
            for c in all_clinics:
                sc = _score_facility_match(clean_hosp, c)
                if sc > best_c_score:
                    best_c_score = sc
                    facility_clinic = c

    if not facility_hospital and not facility_clinic and fname:
        clean_fname = re.sub(r'\.xlsx$|\.csv$', '', fname).strip().lower()
        clean_fname = re.sub(r'[^a-z0-9\s]', ' ', clean_fname).strip()
        fname_tokens = [t for t in clean_fname.split() if t not in IGNORED_FNAME_TOKENS and not t.isdigit() and len(t) >= 3]
        if len(fname_tokens) >= 2:
            for h in all_hospitals:
                combined = f"{getattr(h, 'name', '')} {getattr(h, 'area', '')} {getattr(h, 'location', '')}".lower()
                if all(tok in combined for tok in fname_tokens):
                    facility_hospital = h
                    break
            if not facility_hospital:
                for c in all_clinics:
                    combined = f"{getattr(c, 'name', '')} {getattr(c, 'area', '')} {getattr(c, 'location', '')}".lower()
                    if all(tok in combined for tok in fname_tokens):
                        facility_clinic = c
                        break

    return facility_hospital, facility_clinic


def _bulk_import_doctors_core(records, fname='', forced_hospital=None, forced_clinic=None):
    """
    Shared optimized doctor bulk importer using pre-loaded lookup maps and batch DB writes
    so large Excel batches finish in ~2-4s without hitting worker timeouts.
    """
    created_count = 0
    skipped_count = 0
    errors = []
    created_doctors = []

    if forced_hospital is None and forced_clinic is None:
        all_hospitals = list(Hospital.objects.only('id', 'name', 'area', 'location'))
        all_clinics = list(Clinic.objects.only('id', 'name', 'area', 'location'))
    else:
        all_hospitals = []
        all_clinics = []

    existing_doctors = list(
        Doctor.objects.select_related('user', 'hospital', 'clinic')
        .only(
            'id', 'name', 'specialty', 'photo', 'user_id', 'hospital_id', 'clinic_id',
            'user__id', 'user__email',
            'hospital__id', 'hospital__name', 'hospital__location', 'hospital__area',
            'clinic__id', 'clinic__name', 'clinic__location', 'clinic__area',
        )
        .prefetch_related(
            Prefetch('hospitals', queryset=Hospital.objects.only('id')),
            Prefetch('clinics', queryset=Clinic.objects.only('id')),
        )
    )
    known_fac_names = [getattr(h, 'name', '') for h in all_hospitals] + [getattr(c, 'name', '') for c in all_clinics]
    if forced_hospital:
        known_fac_names.append(getattr(forced_hospital, 'name', ''))
    if forced_clinic:
        known_fac_names.append(getattr(forced_clinic, 'name', ''))
    try:
        storage_photos = list_all_photos(category='doctors')
        photo_index = PhotoMatchIndex(storage_photos, known_facility_names=known_fac_names) if storage_photos else None
    except Exception:
        photo_index = None
    doc_by_name_spec = {}
    doc_by_name = {}
    doc_by_user_email = {}
    doc_hosp_ids = {}
    doc_clinic_ids = {}
    doctor_user_ids = set()

    for d in existing_doctors:
        n_key = _normalize_whitespace(d.name).lower()
        s_key = _normalize_whitespace(d.specialty).lower()
        doc_by_name_spec.setdefault((n_key, s_key), d)
        doc_by_name.setdefault(n_key, d)
        if d.user_id:
            doctor_user_ids.add(d.user_id)
            if d.user and d.user.email:
                doc_by_user_email.setdefault(d.user.email.lower(), d)
        h_ids = {h.id for h in d.hospitals.all()}
        if d.hospital_id:
            h_ids.add(d.hospital_id)
        doc_hosp_ids[d.id] = h_ids
        c_ids = {c.id for c in d.clinics.all()}
        if d.clinic_id:
            c_ids.add(d.clinic_id)
        doc_clinic_ids[d.id] = c_ids

    existing_user_map = {}
    for u in User.objects.only('id', 'email'):
        existing_user_map[u.email.lower()] = (u, u.id in doctor_user_ids)

    pw_cache = {}
    new_users = []
    new_doctors = []
    new_schedules = []
    new_hosp_links = []
    new_clinic_links = []
    existing_hosp_links = []
    existing_clinic_links = []
    primary_hosp_updates = []
    primary_clinic_updates = []
    photo_updates = []

    HospThrough = Doctor.hospitals.through
    ClinicThrough = Doctor.clinics.through

    for idx, rec in enumerate(records, 1):
        full_title_raw = _normalize_whitespace(
            rec.get('displaytitlefullnameenglish', '')
            or rec.get('doctorfullname', '')
        )
        first_name = _normalize_whitespace(rec.get('firstname', ''))
        last_name = _normalize_whitespace(rec.get('lastname', ''))

        if not full_title_raw and not first_name and not last_name:
            if any(k in rec for k in ('facilitynameenglish', 'facilitytype', 'hospitalclinicwellness')):
                errors.append({
                    'record': idx,
                    'name': rec.get('facilitynameenglish') or rec.get('hospitalname') or 'Unknown',
                    'error': "Missing Doctor Name fields (file looks like a Hospital/Facility spreadsheet — please use Bulk Import Healthcare Facilities).",
                    'skipped': False,
                })
            else:
                errors.append({
                    'record': idx,
                    'name': 'Missing Name',
                    'error': "Missing required Doctor Name (First Name / Last Name / Display Title).",
                    'skipped': False,
                })
            continue

        if full_title_raw:
            full_name = full_title_raw
            if forced_hospital is not None or forced_clinic is not None:
                if not re.match(r'^(?:Dr\.?|Mr\.?|Ms\.?|Mrs\.?|Prof\.?)\s', full_name, flags=re.IGNORECASE):
                    full_name = f"Dr. {full_name}"
            if not first_name:
                parts = re.sub(r'^(?:(?:Dr\.?|Doctor|Mr\.?|Ms\.?|Mrs\.?|Prof\.?)\s+)+', '', full_name, flags=re.IGNORECASE).strip().split()
                first_name = parts[0] if parts else 'Doctor'
                last_name = " ".join(parts[1:]) if len(parts) > 1 else 'Specialist'
        else:
            full_name = f"Dr. {first_name} {last_name}".strip()

        if not re.match(r'^(?:Mr\.?|Ms\.?|Mrs\.?|Prof\.?)\s', full_name, flags=re.IGNORECASE):
            full_name = _normalize_whitespace(re.sub(r'^(?:(?:Dr\.?|Doctor)\s+)+', 'Dr. ', full_name, flags=re.IGNORECASE))
        else:
            full_name = _normalize_whitespace(full_name)
        if not full_name or full_name == 'Dr.':
            full_name = 'Dr. Specialist'

        name_ar = _normalize_whitespace(rec.get('doctornamearabic', '') or rec.get('namear', ''))[:255]

        if forced_hospital is not None or forced_clinic is not None:
            facility_hospital = forced_hospital
            facility_clinic = forced_clinic
        else:
            hosp_name = rec.get('hospitalclinicaffiliation', '').strip() or rec.get('hospitalname', '').strip()
            facility_hospital, facility_clinic = _match_facility(hosp_name, fname, all_hospitals, all_clinics)

        gender = rec.get('gender', 'Male').strip().capitalize()
        if gender not in ['Male', 'Female', 'Other']:
            gender = 'Male'

        quals_raw = rec.get('qualificationsdegrees', '').strip() or rec.get('qualifications', '').strip()
        qualifications = [q.strip() for q in quals_raw.split(',') if q.strip()]

        specialty = _normalize_whitespace(
            rec.get('specialty', '')
            or rec.get('speciality', '')
            or (rec.get('department', '') if (forced_hospital or forced_clinic) else '')
            or 'General Medicine'
        )[:128]
        dept = _normalize_whitespace(rec.get('department', '') or (specialty if (forced_hospital or forced_clinic) else ''))[:128]

        interests_raw = (
            rec.get('specialinterestsconditions', '').strip()
            or rec.get('specialintrests', '').strip()
            or rec.get('specialinterests', '').strip()
        )
        special_interests = [s.strip() for s in interests_raw.split(',') if s.strip()]

        exp_raw = rec.get('yearsofexperience', '').strip()
        exp_num = 5
        if exp_raw:
            digits = re.findall(r'\d+', exp_raw)
            if digits:
                try:
                    exp_num = int(digits[0])
                except Exception:
                    exp_num = 5

        country_origin = (_normalize_whitespace(rec.get('countryoforigin', '')) or 'United Arab Emirates')[:128]
        langs_raw = rec.get('languagesspoken', '').strip() or rec.get('languagespoken', '').strip() or rec.get('languages', '').strip()
        languages = [l.strip() for l in langs_raw.split(',') if l.strip()] or ['English', 'Arabic']

        raw_doc_dial = (
            rec.get('countrydialcode', '').strip()
            or rec.get('clinicdialcode', '').strip()
            or rec.get('countrycodearea971uae', '').strip()
            or '+971'
        )
        m_doc_code = re.search(r'(\+\d+)', raw_doc_dial)
        if m_doc_code:
            dial_code = m_doc_code.group(1)[:16]
        elif raw_doc_dial.startswith('+'):
            dial_code = raw_doc_dial[:16]
        else:
            dial_code = f"+{raw_doc_dial}"[:16]

        contact_number = rec.get('contactnumber', '').strip()[:32]
        email = (rec.get('doctoremail', '').strip() or rec.get('email', '').strip())[:254]
        fallback_fac_name = facility_hospital.name if facility_hospital else (facility_clinic.name if facility_clinic else '')
        default_about = f"{full_name} is an experienced specialist at {fallback_fac_name}." if fallback_fac_name else f"{full_name} is an accredited medical specialist."
        about = rec.get('doctorprofilebiography', '').strip() or rec.get('doctorprofile', '').strip() or default_about
        photo = (
            rec.get('doctorphotourl', '').strip()
            or rec.get('doctorimageurl', '').strip()
            or rec.get('doctorphotofilename', '').strip()
            or rec.get('doctorphotofilenameurl', '').strip()
            or rec.get('doctorphoto', '').strip()
            or rec.get('doctorimagefilename', '').strip()
            or rec.get('photourl', '').strip()
            or rec.get('imageurl', '').strip()
            or rec.get('photo', '').strip()
        )
        if photo_index and (not photo or not photo.lower().startswith(('http://', 'https://', 'data:image/'))):
            doc_id_hint = (
                rec.get('doctorid', '').strip()
                or rec.get('licensenumber', '').strip()
                or rec.get('license', '').strip()
                or rec.get('empcode', '').strip()
            )
            fac_parts = []
            if facility_hospital:
                fac_parts.extend([facility_hospital.name or '', facility_hospital.location or '', getattr(facility_hospital, 'area', '') or ''])
            elif facility_clinic:
                fac_parts.extend([facility_clinic.name or '', facility_clinic.location or '', getattr(facility_clinic, 'area', '') or ''])
            fac_parts.extend([
                rec.get('hospitalname', '').strip(),
                rec.get('clinicname', '').strip(),
                rec.get('location', '').strip(),
                rec.get('emiratelocation', '').strip(),
            ])
            fac_text = ' '.join(p for p in fac_parts if p)
            matched_photo = photo_index.match_doctor(
                full_name=full_name,
                facility_text=fac_text,
                photo_field=photo,
                doctor_id=doc_id_hint,
            )
            if not matched_photo and first_name and last_name:
                combined_fl = f"{first_name} {last_name}".strip()
                if combined_fl.lower() != full_name.lower():
                    matched_photo = photo_index.match_doctor(
                        full_name=combined_fl,
                        facility_text=fac_text,
                        photo_field=photo,
                        doctor_id=doc_id_hint,
                    )
            if matched_photo and matched_photo.get('url'):
                photo = matched_photo['url']
            elif photo and not photo.lower().startswith(('http://', 'https://', 'data:image/')):
                photo = ''
        location = (
            rec.get('emiratelocation', '').strip()
            or rec.get('location', '').strip()
            or (facility_hospital.location if facility_hospital else (facility_clinic.location if facility_clinic else 'Dubai'))
        )[:128]

        username = rec.get('usernameemail', '').strip() or rec.get('username', '').strip() or email or f"doc_{first_name.lower()}_{idx}"
        password = rec.get('password', '').strip() or 'Doctor@12345'

        try:
            is_generic_email = bool(
                email and '@' in email and email.split('@')[0].lower().strip() in GENERIC_EMAIL_PREFIXES
            )
            if username and '@' in username:
                user_email = username.lower().strip()
            elif email and not is_generic_email:
                user_email = email.lower().strip()
            elif username:
                user_email = f"{re.sub(r'[^a-z0-9._-]+', '_', username.lower().strip())}@meetadr.local"
            else:
                safe_slug = re.sub(r'[^a-z0-9]+', '_', full_name.lower()).strip('_')
                user_email = f"doc_{safe_slug}_{idx}@meetadr.local"

            n_key = full_name.lower()
            s_key = specialty.lower()

            # 1. Deduplicate by (normalized name, specialty) or normalized name
            dup_doc = doc_by_name_spec.get((n_key, s_key)) or doc_by_name.get(n_key)

            # 2. Personal login email matches an existing doctor ONLY if the doctor name is compatible
            if not dup_doc and user_email and '@' in user_email and not user_email.endswith('@meetadr.local'):
                cand_doc = doc_by_user_email.get(user_email)
                if cand_doc and _names_likely_same_doctor(cand_doc.name, full_name):
                    dup_doc = cand_doc

            if dup_doc:
                linked_new_facility = False
                if facility_hospital:
                    h_ids = doc_hosp_ids.setdefault(dup_doc.id, set())
                    if facility_hospital.id not in h_ids:
                        h_ids.add(facility_hospital.id)
                        existing_hosp_links.append(HospThrough(doctor_id=dup_doc.id, hospital_id=facility_hospital.id))
                        if not dup_doc.hospital_id and not dup_doc.clinic_id:
                            dup_doc.hospital = facility_hospital
                            primary_hosp_updates.append(dup_doc)
                        linked_new_facility = True
                elif facility_clinic:
                    c_ids = doc_clinic_ids.setdefault(dup_doc.id, set())
                    if facility_clinic.id not in c_ids:
                        c_ids.add(facility_clinic.id)
                        existing_clinic_links.append(ClinicThrough(doctor_id=dup_doc.id, clinic_id=facility_clinic.id))
                        if not dup_doc.clinic_id and not dup_doc.hospital_id:
                            dup_doc.clinic = facility_clinic
                            primary_clinic_updates.append(dup_doc)
                        linked_new_facility = True

                if dup_doc and not (dup_doc.photo or '').strip() and photo:
                    dup_doc.photo = photo
                    photo_updates.append(dup_doc)

                if linked_new_facility:
                    created_count += 1
                    created_doctors.append({'id': str(dup_doc.id), 'name': dup_doc.name, 'specialty': dup_doc.specialty})
                    continue
                else:
                    skipped_count += 1
                    fac_info = facility_hospital.name if facility_hospital else (facility_clinic.name if facility_clinic else (dup_doc.hospital.name if dup_doc.hospital else 'Independent'))
                    errors.append({
                        'record': idx,
                        'name': full_name,
                        'error': f"Doctor '{full_name}' ({specialty}) is already affiliated with {fac_info}.",
                        'skipped': True,
                    })
                    continue

            # Allocate unique User account cleanly (prevent collision when Excel assigns shared first-name emails like dr.sandeep@aster.com)
            user = None
            if user_email:
                existing_entry = existing_user_map.get(user_email)
                if not existing_entry:
                    actual_email = user_email[:254]
                    user = User(
                        id=uuid.uuid4(),
                        email=actual_email,
                        password=_hash_bulk_password(password, pw_cache),
                        role=UserRole.DOCTOR,
                        name=full_name[:255],
                    )
                    new_users.append(user)
                    existing_user_map[actual_email] = (user, True)
                elif not existing_entry[1]:
                    user = existing_entry[0]
                    existing_user_map[user_email] = (user, True)
                else:
                    local_slug = re.sub(r'[^a-z0-9]+', '.', re.sub(r'^(Dr\.|Mr\.|Ms\.|Mrs\.|Prof\.)\s*', '', full_name, flags=re.IGNORECASE).lower()).strip('.')
                    domain = user_email.split('@')[1] if '@' in user_email else 'meetadr.local'
                    cand_email = f"dr.{local_slug}@{domain}"[:254] if local_slug else f"doc_{uuid.uuid4().hex[:6]}@meetadr.local"
                    if cand_email in existing_user_map:
                        cand_email = f"doc_{re.sub(r'[^a-z0-9]+', '_', full_name.lower()).strip('_')[:180]}_{uuid.uuid4().hex[:6]}@meetadr.local"
                    user = User(
                        id=uuid.uuid4(),
                        email=cand_email,
                        password=_hash_bulk_password(password, pw_cache),
                        role=UserRole.DOCTOR,
                        name=full_name[:255],
                    )
                    new_users.append(user)
                    existing_user_map[cand_email] = (user, True)

            doc = Doctor(
                id=uuid.uuid4(),
                user=user,
                name=full_name[:255],
                name_ar=name_ar,
                first_name=first_name[:128],
                last_name=last_name[:128],
                gender=gender[:16],
                department=dept,
                qualifications=qualifications,
                specialty=specialty,
                special_interests=special_interests,
                experience_years=exp_num,
                country_of_origin=country_origin,
                languages=languages,
                phone_dial_code=dial_code,
                contact_number=contact_number,
                email=email,
                about=about,
                photo=photo,
                hospital=facility_hospital,
                clinic=facility_clinic,
                location=location,
                consultation_fee=Decimal('350.00'),
                status=FacilityStatus.ACTIVE,
            )
            new_doctors.append(doc)
            if facility_hospital:
                new_hosp_links.append(HospThrough(doctor_id=doc.id, hospital_id=facility_hospital.id))
            elif facility_clinic:
                new_clinic_links.append(ClinicThrough(doctor_id=doc.id, clinic_id=facility_clinic.id))

            new_schedules.append(
                DoctorSchedule(
                    id=uuid.uuid4(),
                    doctor=doc,
                    available_days=['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'],
                    standard_slots=['09:00', '10:00', '11:00', '14:00', '15:00', '16:00'],
                )
            )

            # Update in-memory maps so duplicates/affiliations within the same file resolve immediately
            doc_by_name_spec.setdefault((n_key, s_key), doc)
            doc_by_name.setdefault(n_key, doc)
            if user:
                doc_by_user_email.setdefault(user.email.lower(), doc)
            doc_hosp_ids[doc.id] = {facility_hospital.id} if facility_hospital else set()
            doc_clinic_ids[doc.id] = {facility_clinic.id} if facility_clinic else set()

            created_count += 1
            created_doctors.append({'id': str(doc.id), 'name': doc.name, 'specialty': doc.specialty})
        except Exception as e:
            raw_err = str(e).strip()
            errors.append({'record': idx, 'name': full_name, 'error': raw_err, 'skipped': False})

    # Flush all writes in batched transactions
    with transaction.atomic():
        if new_users:
            User.objects.bulk_create(new_users, batch_size=100)
        if new_doctors:
            Doctor.objects.bulk_create(new_doctors, batch_size=100)
        if new_hosp_links:
            HospThrough.objects.bulk_create(new_hosp_links, batch_size=100, ignore_conflicts=True)
        if new_clinic_links:
            ClinicThrough.objects.bulk_create(new_clinic_links, batch_size=100, ignore_conflicts=True)
        if new_schedules:
            DoctorSchedule.objects.bulk_create(new_schedules, batch_size=100)
        if existing_hosp_links:
            HospThrough.objects.bulk_create(existing_hosp_links, batch_size=100, ignore_conflicts=True)
        if existing_clinic_links:
            ClinicThrough.objects.bulk_create(existing_clinic_links, batch_size=100, ignore_conflicts=True)
        if primary_hosp_updates:
            Doctor.objects.bulk_update(primary_hosp_updates, ['hospital'], batch_size=100)
        if primary_clinic_updates:
            Doctor.objects.bulk_update(primary_clinic_updates, ['clinic'], batch_size=100)
        if photo_updates:
            Doctor.objects.bulk_update(photo_updates, ['photo'], batch_size=100)

    return created_count, skipped_count, errors, created_doctors


class AdminBulkImportDoctorsView(views.APIView):
    """
    Bulk import doctors from Excel (.xlsx) or CSV (.csv).
    POST /api/v1/admin/import/doctors/
    """
    permission_classes = [IsPlatformAdmin]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            raise ValidationError({'file': 'Please upload an .xlsx or .csv file.'})

        fname = uploaded_file.name.lower()
        content = uploaded_file.read()

        try:
            if fname.endswith('.xlsx'):
                matrix = parse_xlsx_cells(content)
            elif fname.endswith('.csv'):
                matrix = parse_csv_cells(content)
            else:
                raise ValidationError({'file': 'Only .xlsx and .csv file formats are supported.'})
        except Exception as e:
            return Response({'error': f'Failed to parse file: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)

        if uploaded_file.size > 25 * 1024 * 1024:
            raise ValidationError({'file': 'File size exceeds maximum limit of 25 MB.'})

        records = extract_records(matrix)
        if not records:
            return Response({'error': 'No data records found in file.'}, status=status.HTTP_400_BAD_REQUEST)

        if len(records) > 500:
            return Response({'error': f'Batch size exceeds maximum limit of 500 records (found {len(records)}). Please split your file into smaller batches.'}, status=status.HTTP_400_BAD_REQUEST)

        created_count, skipped_count, errors, created_doctors = _bulk_import_doctors_core(
            records, fname=fname
        )

        log_audit_event(
            action="BULK_IMPORT_DOCTORS",
            target_model="Doctor",
            target_id="bulk",
            actor=request.user,
            change_summary={"total": len(records), "imported": created_count, "errors": len(errors)},
            request=request
        )

        status_code = status.HTTP_201_CREATED if created_count > 0 else (status.HTTP_200_OK if skipped_count > 0 else status.HTTP_400_BAD_REQUEST)
        if created_count > 0 and skipped_count > 0:
            summary_msg = f"Import completed: {created_count} doctor(s) imported, {skipped_count} existing record(s) skipped."
        elif created_count > 0:
            summary_msg = f"Successfully imported {created_count} doctor(s) into the database."
        elif skipped_count > 0:
            summary_msg = f"All {skipped_count} doctor(s) in this file already exist in the database (skipped to prevent duplicates)."
        else:
            real_errs = [e['error'] for e in errors if not e.get('skipped')]
            summary_msg = f"Import failed: {real_errs[0]}" if real_errs else "No doctor records could be imported."

        return Response({
            'success': created_count > 0 or skipped_count > 0,
            'total_records': len(records),
            'imported': created_count,
            'skipped': skipped_count,
            'errors': errors,
            'doctors': created_doctors,
            'message': summary_msg,
            'error': summary_msg if created_count == 0 and skipped_count == 0 else None,
        }, status=status_code)


class AdminBulkImportHospitalsView(views.APIView):
    """
    Bulk import hospitals/clinics from Excel (.xlsx) or CSV (.csv).
    POST /api/v1/admin/import/hospitals/
    """
    permission_classes = [IsPlatformAdmin]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            raise ValidationError({'file': 'Please upload an .xlsx or .csv file.'})

        fname = uploaded_file.name.lower()
        content = uploaded_file.read()

        try:
            if fname.endswith('.xlsx'):
                matrix = parse_xlsx_cells(content)
            elif fname.endswith('.csv'):
                matrix = parse_csv_cells(content)
            else:
                raise ValidationError({'file': 'Only .xlsx and .csv file formats are supported.'})
        except Exception as e:
            return Response({'error': f'Failed to parse file: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)

        if uploaded_file.size > 25 * 1024 * 1024:
            raise ValidationError({'file': 'File size exceeds maximum limit of 25 MB.'})

        records = extract_records(matrix)
        if not records:
            return Response({'error': 'No data records found in file.'}, status=status.HTTP_400_BAD_REQUEST)

        if len(records) > 500:
            return Response({'error': f'Batch size exceeds maximum limit of 500 records (found {len(records)}). Please split your file into smaller batches.'}, status=status.HTTP_400_BAD_REQUEST)

        created_count = 0
        skipped_count = 0
        errors = []
        created_facilities = []

        # Pre-load lightweight lookup sets to avoid per-row DB roundtrips & heavy photo blob reads
        existing_hosp_names = {
            _normalize_whitespace(n).lower(): (e or 'UAE')
            for n, e in Hospital.objects.values_list('name', 'emirate')
        }
        existing_clinic_names = {
            _normalize_whitespace(n).lower(): (e or 'UAE')
            for n, e in Clinic.objects.values_list('name', 'emirate')
        }
        existing_hosp_emails = {
            (me or '').lower(): (e or 'UAE')
            for me, e in Hospital.objects.exclude(manager_email='').values_list('manager_email', 'emirate')
        }
        for ae, e in Hospital.objects.filter(admin_user__isnull=False).values_list('admin_user__email', 'emirate'):
            if ae:
                existing_hosp_emails[ae.lower()] = e or 'UAE'
        existing_clinic_emails = {
            (me or '').lower(): (e or 'UAE')
            for me, e in Clinic.objects.exclude(manager_email='').values_list('manager_email', 'emirate')
        }
        for ae, e in Clinic.objects.filter(admin_user__isnull=False).values_list('admin_user__email', 'emirate'):
            if ae:
                existing_clinic_emails[ae.lower()] = e or 'UAE'
        existing_phones = {
            p: (e or 'UAE')
            for p, e in Hospital.objects.exclude(phone='').values_list('phone', 'emirate')
        }
        for p, e in Clinic.objects.exclude(phone='').values_list('phone', 'emirate'):
            if p:
                existing_phones.setdefault(p, e or 'UAE')

        existing_user_map = {
            email.lower(): u
            for email, u in ((u.email, u) for u in User.objects.only('id', 'email'))
        }
        pw_cache = {}

        try:
            hosp_photos = list_all_photos(category='hospitals')
            hosp_photo_index = FacilityPhotoMatchIndex(hosp_photos) if hosp_photos else None
        except Exception:
            hosp_photo_index = None
        try:
            hosp_logos = list_all_photos(category='logos')
            hosp_logo_index = FacilityPhotoMatchIndex(hosp_logos) if hosp_logos else None
        except Exception:
            hosp_logo_index = None

        hosp_name_counts = {}
        for rec_item in records:
            rn = _normalize_whitespace(
                rec_item.get('facilitynameenglish', '')
                or rec_item.get('hospitalname', '')
                or rec_item.get('facilityname', '')
                or rec_item.get('name', '')
            )
            if rn:
                rk = re.sub(r'[^a-z0-9]+', '', rn.lower())
                hosp_name_counts[rk] = hosp_name_counts.get(rk, 0) + 1
        for hn in list(existing_hosp_names.keys()) + list(existing_clinic_names.keys()):
            rk = re.sub(r'[^a-z0-9]+', '', hn.lower())
            hosp_name_counts[rk] = hosp_name_counts.get(rk, 0) + 1

        for idx, rec in enumerate(records, 1):
            h_name = _normalize_whitespace(
                rec.get('facilitynameenglish', '')
                or rec.get('hospitalname', '')
                or rec.get('facilityname', '')
                or rec.get('name', '')
            )
            if not h_name:
                if any(k in rec for k in ('firstname', 'lastname', 'doctorid', 'displaytitlefullnameenglish', 'doctorfullname')):
                    doc_label = rec.get('displaytitlefullnameenglish') or f"{rec.get('firstname', '')} {rec.get('lastname', '')}".strip() or 'Unknown'
                    errors.append({
                        'record': idx,
                        'name': doc_label,
                        'error': "Missing 'Facility Name (English)' (this file looks like a Doctor template — please use Bulk Import Doctors instead).",
                        'skipped': False,
                    })
                else:
                    errors.append({
                        'record': idx,
                        'name': 'Missing Facility Name',
                        'error': "Missing required 'Facility Name (English)' field.",
                        'skipped': False,
                    })
                continue

            name_ar = rec.get('facilitynamearabic', '').strip()
            category_raw = (
                rec.get('facilitytype', '').strip()
                or rec.get('hospitalclinicwellness', '').strip()
                or 'Hospital'
            )
            cat_norm = category_raw.capitalize()
            if cat_norm not in ['Hospital', 'Clinic', 'Wellness']:
                cat_norm = 'Hospital'

            is_clinic = cat_norm == 'Clinic'
            country = rec.get('country', '').strip() or 'United Arab Emirates'
            emirate = (
                rec.get('emirateprovince', '').strip()
                or rec.get('emiratesprovince', '').strip()
                or rec.get('emirate', '').strip()
                or 'Dubai'
            )
            area = rec.get('areasubdistrict', '').strip() or rec.get('area', '').strip()
            clean_area = re.sub(r'\s*\([^)]*\)\s*$', '', area).strip() if area else ''
            if emirate and clean_area and emirate.lower() != clean_area.lower():
                loc_val = f"{emirate} - {clean_area}"
            else:
                loc_val = emirate or clean_area or 'Dubai'
            address = (
                rec.get('address', '').strip()
                or rec.get('addressoforganization', '').strip()
                or f"{emirate}, UAE"
            )

            lat_val = rec.get('latitude', '').strip()
            lng_val = rec.get('longitude', '').strip()
            lat = None
            lng = None
            try:
                if lat_val:
                    lat = Decimal(str(float(lat_val)))
            except:
                pass
            try:
                if lng_val:
                    lng = Decimal(str(float(lng_val)))
            except:
                pass

            raw_dial = (
                rec.get('countrydialcode', '').strip()
                or rec.get('countrycodearea971uae', '').strip()
                or '+971'
            )
            m_code = re.search(r'(\+\d+)', raw_dial)
            if m_code:
                dial_code = m_code.group(1)[:16]
            elif raw_dial.startswith('+'):
                dial_code = raw_dial[:16]
            else:
                dial_code = f"+{raw_dial}"[:16]

            main_phone = (
                rec.get('mainnumber', '').strip()
                or rec.get('hospitalmainnumber', '').strip()
                or rec.get('phone', '').strip()
                or '+971 4 000 0000'
            )
            website = rec.get('website', '').strip()
            about = (
                rec.get('facilityprofile', '').strip()
                or rec.get('hospitalprofile', '').strip()
                or f"{h_name} is an accredited healthcare facility in {emirate}."
            )
            photo = (
                rec.get('facilityimageurl', '').strip()
                or rec.get('facilityimagefilename', '').strip()
                or rec.get('facilityimage', '').strip()
                or rec.get('hospitalimage', '').strip()
                or rec.get('imageurl', '').strip()
                or rec.get('photo', '').strip()
            )
            logo = (
                rec.get('facilitylogourl', '').strip()
                or rec.get('facilitylogofilename', '').strip()
                or rec.get('facilitylogo', '').strip()
                or rec.get('hospitallogo', '').strip()
                or rec.get('logourl', '').strip()
                or rec.get('logo', '').strip()
            )
            fac_loc_hint = ' '.join(p for p in [emirate, clean_area, loc_val] if p)
            is_dup_fac_name = hosp_name_counts.get(re.sub(r'[^a-z0-9]+', '', h_name.lower()), 1) > 1
            if hosp_photo_index and (not photo or not photo.lower().startswith(('http://', 'https://', 'data:image/'))):
                matched_hphoto = hosp_photo_index.match_facility(
                    facility_name=h_name,
                    location_text=fac_loc_hint,
                    photo_field=photo,
                    is_duplicate_name=is_dup_fac_name,
                )
                if matched_hphoto and matched_hphoto.get('url'):
                    photo = matched_hphoto['url']
                elif photo and not photo.lower().startswith(('http://', 'https://', 'data:image/')):
                    photo = ''
            if hosp_logo_index and (not logo or not logo.lower().startswith(('http://', 'https://', 'data:image/'))):
                matched_hlogo = hosp_logo_index.match_facility(
                    facility_name=h_name,
                    location_text=fac_loc_hint,
                    photo_field=logo,
                    is_duplicate_name=is_dup_fac_name,
                )
                if matched_hlogo and matched_hlogo.get('url'):
                    logo = matched_hlogo['url']
                elif logo and not logo.lower().startswith(('http://', 'https://', 'data:image/')):
                    logo = ''
            ins_raw = (
                rec.get('acceptedinsurances', '').strip()
                or rec.get('acceptedinsurance', '').strip()
                or rec.get('insurance', '').strip()
                or rec.get('insurances', '').strip()
                or rec.get('insuranceplans', '').strip()
            )

            mgr_name = rec.get('managername', '').strip()
            mgr_phone = (
                rec.get('managerphone', '').strip()
                or rec.get('managerphonenumber', '').strip()
                or rec.get('managercontact', '').strip()
                or rec.get('managercontactnumber', '').strip()
                or next((v.strip() for k, v in rec.items() if k.startswith('managerphone')), '')
            )
            if mgr_phone:
                clean_digits = re.sub(r'[^0-9]', '', mgr_phone)
                if not mgr_phone.startswith('+'):
                    if mgr_phone.startswith('00'):
                        mgr_phone = f"+{clean_digits[2:]}"
                    elif clean_digits.startswith('971'):
                        mgr_phone = f"+{clean_digits}"
                    elif clean_digits.startswith('0'):
                        mgr_phone = f"{dial_code}{clean_digits[1:]}"
                    else:
                        mgr_phone = f"{dial_code}{clean_digits}"

            mgr_email = rec.get('manageremail', '').strip() or rec.get('mangeremail', '').strip()

            username = (
                rec.get('adminusernameloginemailid', '').strip()
                or rec.get('adminusername', '').strip()
                or rec.get('username', '').strip()
                or mgr_email
                or f"fac_{normalize_key(h_name)[:12]}_{idx}"
            )
            password = rec.get('adminpassword', '').strip() or rec.get('password', '').strip() or 'Facility@12345'

            try:
                user_email = (mgr_email or (username if '@' in username else f"{username}@meetadr.local")).lower().strip()

                # De-duplication check using pre-loaded maps (zero extra queries)
                h_key = h_name.lower()
                dup_emirate = existing_hosp_names.get(h_key) or existing_clinic_names.get(h_key)
                if not dup_emirate and user_email and '@' in user_email and not user_email.endswith('@meetadr.local'):
                    dup_emirate = existing_hosp_emails.get(user_email) or existing_clinic_emails.get(user_email)
                if not dup_emirate and main_phone and len(main_phone) >= 7 and main_phone != '+971 4 000 0000':
                    dup_emirate = existing_phones.get(main_phone)

                if dup_emirate:
                    skipped_count += 1
                    errors.append({
                        'record': idx,
                        'name': h_name,
                        'error': f"Facility '{h_name}' ({dup_emirate}) already exists in the system.",
                        'skipped': True
                    })
                    continue

                user = None
                if user_email:
                    existing_u = existing_user_map.get(user_email)
                    if existing_u and (
                        existing_u.role != UserRole.HOSPITAL
                        or hasattr(existing_u, 'hospital_facility')
                        or hasattr(existing_u, 'clinic_facility')
                    ):
                        local_part = user_email.split('@')[0][:32]
                        user_email = f"{local_part}_{uuid.uuid4().hex[:6]}@hospital.meetadr.local"
                        existing_u = existing_user_map.get(user_email)
                    if not existing_u:
                        user = User(
                            id=uuid.uuid4(),
                            email=user_email[:254],
                            password=_hash_bulk_password(password, pw_cache),
                            role=UserRole.HOSPITAL,
                            name=(mgr_name or h_name)[:255],
                        )
                        user.save()
                        existing_user_map[user_email] = user
                    else:
                        user = existing_u

                if is_clinic:
                    fac = Clinic.objects.create(
                        name=h_name,
                        country=country,
                        emirate=emirate,
                        location=loc_val,
                        area=area,
                        address=address,
                        latitude=lat,
                        longitude=lng,
                        phone_dial_code=dial_code,
                        phone=main_phone,
                        operating_hours=rec.get('operatinghours', '').strip() or '08:00 - 21:00',
                        primary_specialty=rec.get('primaryspecialty', '').strip() or 'General Medicine',
                        website=website,
                        about=about,
                        photo=photo,
                        logo=logo,
                        insurance_plans=ins_raw,
                        facility_category='Clinic',
                        manager_name=mgr_name,
                        manager_phone=mgr_phone,
                        manager_email=mgr_email,
                        admin_user=user,
                        status=FacilityStatus.ACTIVE,
                    )
                else:
                    fac = Hospital.objects.create(
                        name=h_name,
                        country=country,
                        emirate=emirate,
                        location=loc_val,
                        area=area,
                        address=address,
                        latitude=lat,
                        longitude=lng,
                        phone_dial_code=dial_code,
                        phone=main_phone,
                        operating_hours=rec.get('operatinghours', '').strip() or '24/7',
                        website=website,
                        about=about,
                        photo=photo,
                        logo=logo,
                        insurance_plans=ins_raw,
                        facility_category=cat_norm,
                        manager_name=mgr_name,
                        manager_phone=mgr_phone,
                        manager_email=mgr_email,
                        admin_user=user,
                        status=FacilityStatus.ACTIVE,
                    )

                if is_clinic:
                    existing_clinic_names[h_key] = emirate or 'UAE'
                    if user_email and not user_email.endswith('@meetadr.local'):
                        existing_clinic_emails[user_email] = emirate or 'UAE'
                else:
                    existing_hosp_names[h_key] = emirate or 'UAE'
                    if user_email and not user_email.endswith('@meetadr.local'):
                        existing_hosp_emails[user_email] = emirate or 'UAE'
                if main_phone and len(main_phone) >= 7:
                    existing_phones.setdefault(main_phone, emirate or 'UAE')

                created_count += 1
                created_facilities.append({'id': str(fac.id), 'name': fac.name, 'type': 'clinic' if is_clinic else 'hospital'})
            except Exception as e:
                raw_err = str(e).strip()
                if 'character varying' in raw_err or 'value too long' in raw_err:
                    clean_err = f"One of the text fields for '{h_name}' exceeds maximum allowed length."
                elif 'unique constraint' in raw_err or 'duplicate key' in raw_err:
                    clean_err = f"A facility with name or email '{h_name}' already exists in the system."
                else:
                    clean_err = raw_err
                errors.append({'record': idx, 'name': h_name, 'error': clean_err, 'skipped': False})

        log_audit_event(
            action="BULK_IMPORT_HOSPITALS",
            target_model="Hospital",
            target_id="bulk",
            actor=request.user,
            change_summary={"total": len(records), "imported": created_count, "errors": len(errors)},
            request=request
        )

        status_code = status.HTTP_201_CREATED if created_count > 0 else (status.HTTP_200_OK if skipped_count > 0 else status.HTTP_400_BAD_REQUEST)
        if created_count > 0 and skipped_count > 0:
            summary_msg = f"Import completed: {created_count} facility/facilities imported, {skipped_count} existing record(s) skipped."
        elif created_count > 0:
            summary_msg = f"Successfully imported {created_count} facility/facilities into the database."
        elif skipped_count > 0:
            summary_msg = f"All {skipped_count} facility/facilities in this file already exist in the database (skipped to prevent duplicates)."
        else:
            real_errs = [e['error'] for e in errors if not e.get('skipped')]
            summary_msg = f"Import failed: {real_errs[0]}" if real_errs else "No facility records could be imported."

        return Response({
            'success': created_count > 0 or skipped_count > 0,
            'total_records': len(records),
            'imported': created_count,
            'skipped': skipped_count,
            'errors': errors,
            'facilities': created_facilities,
            'message': summary_msg,
            'error': summary_msg if created_count == 0 and skipped_count == 0 else None,
        }, status=status_code)


class FacilityBulkImportDoctorsView(views.APIView):
    """
    Facility-scoped bulk doctor import for hospital/clinic administrators.
    POST /api/v1/facility/doctors/import/
    """
    permission_classes = [IsFacilityAdmin]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        fac_type, facility = get_facility_for_user(request.user)
        if not facility:
            raise PermissionDenied("User is not associated with an active healthcare facility.")

        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            raise ValidationError({'file': 'Please upload an .xlsx or .csv file.'})

        fname = uploaded_file.name.lower()
        content = uploaded_file.read()

        try:
            if fname.endswith('.xlsx'):
                matrix = parse_xlsx_cells(content)
            elif fname.endswith('.csv'):
                matrix = parse_csv_cells(content)
            else:
                raise ValidationError({'file': 'Only .xlsx and .csv file formats are supported.'})
        except Exception as e:
            return Response({'error': f'Failed to parse file: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)

        if uploaded_file.size > 25 * 1024 * 1024:
            raise ValidationError({'file': 'File size exceeds maximum limit of 25 MB.'})

        records = extract_records(matrix)
        if not records:
            return Response({'error': 'No data records found in file.'}, status=status.HTTP_400_BAD_REQUEST)

        if len(records) > 500:
            return Response({'error': f'Batch size exceeds maximum limit of 500 records (found {len(records)}). Please split your file into smaller batches.'}, status=status.HTTP_400_BAD_REQUEST)

        is_hosp = fac_type == 'hospital'
        created_count, skipped_count, errors, created_doctors = _bulk_import_doctors_core(
            records,
            fname=fname,
            forced_hospital=facility if is_hosp else None,
            forced_clinic=facility if not is_hosp else None,
        )

        status_code = status.HTTP_201_CREATED if created_count > 0 else (status.HTTP_200_OK if skipped_count > 0 else status.HTTP_400_BAD_REQUEST)
        if created_count > 0 and skipped_count > 0:
            summary_msg = f"Import completed: {created_count} doctor(s) imported, {skipped_count} existing record(s) skipped."
        elif created_count > 0:
            summary_msg = f"Successfully imported {created_count} doctor(s) into {facility.name}."
        elif skipped_count > 0:
            summary_msg = f"All {skipped_count} doctor(s) in this file already exist in {facility.name} (skipped to prevent duplicates)."
        else:
            real_errs = [e['error'] for e in errors if not e.get('skipped')]
            summary_msg = f"Import failed: {real_errs[0]}" if real_errs else "No doctor records could be imported."

        return Response({
            'success': created_count > 0 or skipped_count > 0,
            'total_records': len(records),
            'imported': created_count,
            'skipped': skipped_count,
            'errors': errors,
            'doctors': created_doctors,
            'message': summary_msg,
            'error': summary_msg if created_count == 0 and skipped_count == 0 else None,
        }, status=status_code)


class DownloadTemplateView(views.APIView):
    """
    Download official blank master Excel template for Doctors or Hospitals.
    GET /api/v1/admin/import/template/doctors/
    GET /api/v1/admin/import/template/hospitals/
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request, target):
        candidate_dirs = [settings.BASE_DIR, settings.BASE_DIR.parent]
        file_path = None
        fname = ''
        is_empty_variant = str(request.query_params.get('empty', '')).lower() in ['1', 'true', 'yes'] or '_empty' in target

        clean_target = target.replace('_empty', '')
        if clean_target in ['doctors', 'doctor']:
            if is_empty_variant:
                fname = 'Sample_Bulk_Doctors_Empty.xlsx'
                for d in candidate_dirs:
                    p = os.path.join(d, fname)
                    if os.path.exists(p):
                        file_path = p
                        break
            if not file_path:
                fname = 'Doctor Template.xlsx'
                for d in candidate_dirs:
                    p = os.path.join(d, fname)
                    if os.path.exists(p):
                        file_path = p
                        break
            if not file_path:
                for d in candidate_dirs:
                    p = os.path.join(d, 'Template - Doctors Data.xlsx')
                    if os.path.exists(p):
                        file_path = p
                        fname = 'Template - Doctors Data.xlsx'
                        break
        elif clean_target in ['hospitals', 'hospital']:
            if is_empty_variant:
                fname = 'Sample_Bulk_Hospitals_Empty.xlsx'
                for d in candidate_dirs:
                    p = os.path.join(d, fname)
                    if os.path.exists(p):
                        file_path = p
                        break
            if not file_path:
                fname = 'Hospital Template.xlsx'
                for d in candidate_dirs:
                    p = os.path.join(d, fname)
                    if os.path.exists(p):
                        file_path = p
                        break
            if not file_path:
                for d in candidate_dirs:
                    p = os.path.join(d, 'Template - HOSPTIAL Data.xlsx')
                    if os.path.exists(p):
                        file_path = p
                        fname = 'Template - HOSPTIAL Data.xlsx'
                        break
        else:
            raise ValidationError({'target': 'Invalid template target. Use "doctors" or "hospitals".'})

        if not file_path or not os.path.exists(file_path):
            return Response({'error': 'Template file not found on server.'}, status=status.HTTP_404_NOT_FOUND)

        response = FileResponse(open(file_path, 'rb'), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{fname}"'
        return response
