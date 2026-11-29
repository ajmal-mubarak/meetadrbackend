"""Excel & CSV Bulk Importers for Doctors and Facilities."""
import os
import io
import re
import csv
import zipfile
import xml.etree.ElementTree as ET
from decimal import Decimal
from django.db.models import Q
from django.conf import settings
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

        created_count = 0
        skipped_count = 0
        errors = []
        created_doctors = []

        all_hospitals = {h.name.lower(): h for h in Hospital.objects.all()}
        all_clinics = {c.name.lower(): c for c in Clinic.objects.all()}

        for idx, rec in enumerate(records, 1):
            first_name = rec.get('firstname', '').strip()
            last_name = rec.get('lastname', '').strip()

            if not first_name and not last_name:
                continue

            full_name = rec.get('displaytitlefullnameenglish', '').strip() or f"Dr. {first_name} {last_name}".strip()
            if not full_name or full_name == 'Dr.':
                full_name = rec.get('doctorfullname', '').strip() or 'Dr. Specialist'
            full_name = re.sub(r'^(Dr\.\s*)+', 'Dr. ', full_name, flags=re.IGNORECASE).strip()

            name_ar = rec.get('doctornamearabic', '').strip() or rec.get('namear', '').strip() or None

            hosp_name = rec.get('hospitalclinicaffiliation', '').strip() or rec.get('hospitalname', '').strip()
            facility_hospital = None
            facility_clinic = None

            if hosp_name and not hosp_name.lower().startswith('independent'):
                clean_hosp = hosp_name.split('(')[0].split('—')[0].split('-')[0].strip().lower()
                # 1. Exact match first
                for name_k, h in all_hospitals.items():
                    if clean_hosp == name_k:
                        facility_hospital = h
                        break
                # 2. Longest substring match
                if not facility_hospital:
                    for name_k, h in sorted(all_hospitals.items(), key=lambda x: len(x[0]), reverse=True):
                        if clean_hosp in name_k or name_k in clean_hosp:
                            facility_hospital = h
                            break
                if not facility_hospital:
                    for name_k, c in all_clinics.items():
                        if clean_hosp == name_k:
                            facility_clinic = c
                            break
                if not facility_clinic:
                    for name_k, c in sorted(all_clinics.items(), key=lambda x: len(x[0]), reverse=True):
                        if clean_hosp in name_k or name_k in clean_hosp:
                            facility_clinic = c
                            break

            # Fallback to filename matching if hosp_name wasn't matched to any known facility
            if not facility_hospital and not facility_clinic and fname:
                clean_fname = re.sub(r'\.xlsx$|\.csv$', '', fname).strip().lower()
                clean_fname = re.sub(r'[^a-zA-Z0-9\s]', ' ', clean_fname).strip()
                for name_k, h in sorted(all_hospitals.items(), key=lambda x: len(x[0]), reverse=True):
                    if clean_fname in name_k or name_k in clean_fname:
                        facility_hospital = h
                        break
                if not facility_hospital:
                    for name_k, c in sorted(all_clinics.items(), key=lambda x: len(x[0]), reverse=True):
                        if clean_fname in name_k or name_k in clean_fname:
                            facility_clinic = c
                            break

            dept = rec.get('department', '').strip()
            gender = rec.get('gender', 'Male').strip().capitalize()
            if gender not in ['Male', 'Female', 'Other']:
                gender = 'Male'

            quals_raw = rec.get('qualificationsdegrees', '').strip() or rec.get('qualifications', '').strip()
            qualifications = [q.strip() for q in quals_raw.split(',') if q.strip()]

            specialty = rec.get('specialty', '').strip() or rec.get('speciality', '').strip() or 'General Medicine'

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
                    except:
                        exp_num = 5

            country_origin = rec.get('countryoforigin', '').strip() or 'United Arab Emirates'

            langs_raw = rec.get('languagesspoken', '').strip() or rec.get('languagespoken', '').strip() or rec.get('languages', '').strip()
            languages = [l.strip() for l in langs_raw.split(',') if l.strip()] or ['English', 'Arabic']

            raw_doc_dial = rec.get('countrydialcode', '').strip() or rec.get('clinicdialcode', '').strip() or rec.get('countrycodearea971uae', '').strip() or '+971'
            m_doc_code = re.search(r'(\+\d+)', raw_doc_dial)
            if m_doc_code:
                dial_code = m_doc_code.group(1)[:16]
            elif raw_doc_dial.startswith('+'):
                dial_code = raw_doc_dial[:16]
            else:
                dial_code = f"+{raw_doc_dial}"[:16]
            contact_number = rec.get('contactnumber', '').strip()
            email = rec.get('doctoremail', '').strip() or rec.get('email', '').strip()
            about = rec.get('doctorprofilebiography', '').strip() or rec.get('doctorprofile', '').strip() or f"{full_name} is an accredited medical specialist."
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
            location = rec.get('emiratelocation', '').strip() or rec.get('location', '').strip() or (facility_hospital.location if facility_hospital else (facility_clinic.location if facility_clinic else 'Dubai'))

            username = rec.get('usernameemail', '').strip() or rec.get('username', '').strip() or email or f"doc_{first_name.lower()}_{idx}"
            password = rec.get('password', '').strip() or 'Doctor@12345'

            try:
                # Check for shared generic facility emails (e.g. info@asterhospital.com, appointments@...)
                GENERIC_EMAIL_PREFIXES = {'info', 'contact', 'admin', 'support', 'help', 'reception', 'enquiry', 'enquiries', 'frontdesk', 'care', 'customercare', 'appointments', 'appointment'}
                is_generic_email = False
                if email and '@' in email:
                    local_part = email.split('@')[0].lower().strip()
                    if local_part in GENERIC_EMAIL_PREFIXES:
                        is_generic_email = True

                # Determine unique doctor login account email: prefer doctor's explicit username
                if username and '@' in username:
                    user_email = username.lower().strip()
                elif email and not is_generic_email:
                    user_email = email.lower().strip()
                elif username:
                    user_email = f"{username.lower().strip()}@meetadr.local"
                else:
                    safe_slug = re.sub(r'[^a-zA-Z0-9]', '_', full_name.lower()).strip('_')
                    user_email = f"doc_{safe_slug}_{idx}@meetadr.local"

                # De-duplication check: avoid creating duplicate doctors
                # Only genuine duplicates: same doctor name (or unique personal account email)
                dup_doc = None
                if user_email and '@' in user_email and not user_email.endswith('@meetadr.local'):
                    dup_doc = Doctor.objects.filter(user__email__iexact=user_email).first()

                if not dup_doc:
                    dup_doc = Doctor.objects.filter(name__iexact=full_name, specialty__iexact=specialty).first()

                if not dup_doc:
                    dup_doc = Doctor.objects.filter(name__iexact=full_name).first()

                if dup_doc:
                    # Check if incoming record has an affiliated hospital/clinic to link
                    linked_new_facility = False
                    if facility_hospital:
                        already_linked = (dup_doc.hospital_id == facility_hospital.id) or dup_doc.hospitals.filter(id=facility_hospital.id).exists()
                        if not already_linked:
                            dup_doc.hospitals.add(facility_hospital)
                            if not dup_doc.hospital:
                                dup_doc.hospital = facility_hospital
                                dup_doc.save(update_fields=['hospital'])
                            linked_new_facility = True
                    elif facility_clinic:
                        already_linked = (dup_doc.clinic_id == facility_clinic.id) or dup_doc.clinics.filter(id=facility_clinic.id).exists()
                        if not already_linked:
                            dup_doc.clinics.add(facility_clinic)
                            if not dup_doc.clinic:
                                dup_doc.clinic = facility_clinic
                                dup_doc.save(update_fields=['clinic'])
                            linked_new_facility = True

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
                            'skipped': True
                        })
                        continue

                # User account
                user = None
                if user_email:
                    existing_user = User.objects.filter(email__iexact=user_email).first()
                    if not existing_user:
                        user = User.objects.create_user(
                            email=user_email,
                            password=password,
                            role=UserRole.DOCTOR,
                            name=full_name,
                        )
                    elif not hasattr(existing_user, 'doctor_profile'):
                        user = existing_user
                    else:
                        # Email collision with another doctor; assign unique local email
                        safe_slug = re.sub(r'[^a-zA-Z0-9]', '_', full_name.lower()).strip('_')
                        unique_email = f"doc_{safe_slug}_{uuid.uuid4().hex[:6]}@meetadr.local"
                        user = User.objects.create_user(
                            email=unique_email,
                            password=password,
                            role=UserRole.DOCTOR,
                            name=full_name,
                        )

                doc = Doctor.objects.create(
                    user=user,
                    name=full_name,
                    name_ar=name_ar,
                    first_name=first_name,
                    last_name=last_name,
                    gender=gender,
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

                if facility_hospital:
                    doc.hospitals.add(facility_hospital)
                elif facility_clinic:
                    doc.clinics.add(facility_clinic)

                # Initialize schedule
                DoctorSchedule.objects.create(
                    doctor=doc,
                    available_days=['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'],
                    standard_slots=['09:00', '10:00', '11:00', '14:00', '15:00', '16:00'],
                )

                created_count += 1
                created_doctors.append({'id': str(doc.id), 'name': doc.name, 'specialty': doc.specialty})
            except Exception as e:
                raw_err = str(e).strip()
                if 'character varying' in raw_err or 'value too long' in raw_err:
                    clean_err = f"One of the text fields for doctor '{full_name}' exceeds maximum allowed length."
                elif 'unique constraint' in raw_err or 'duplicate key' in raw_err:
                    clean_err = f"A doctor account with email '{user_email or full_name}' already exists in the system."
                else:
                    clean_err = raw_err
                errors.append({'record': idx, 'name': full_name, 'error': clean_err, 'skipped': False})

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

        for idx, rec in enumerate(records, 1):
            h_name = (
                rec.get('facilitynameenglish', '').strip()
                or rec.get('hospitalname', '').strip()
                or rec.get('facilityname', '').strip()
                or rec.get('name', '').strip()
            )
            if not h_name:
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
                user_email = mgr_email or (username if '@' in username else f"{username}@meetadr.local")

                # De-duplication check: avoid creating duplicate hospitals/clinics
                dup_fac = Hospital.objects.filter(name__iexact=h_name).first() or Clinic.objects.filter(name__iexact=h_name).first()
                if not dup_fac and user_email and '@' in user_email and not user_email.endswith('@meetadr.local'):
                    dup_fac = Hospital.objects.filter(Q(manager_email__iexact=user_email) | Q(admin_user__email__iexact=user_email)).first() or                               Clinic.objects.filter(Q(manager_email__iexact=user_email) | Q(admin_user__email__iexact=user_email)).first()

                if not dup_fac and main_phone and len(main_phone) >= 7 and main_phone != '+971 4 000 0000':
                    dup_fac = Hospital.objects.filter(phone=main_phone).first() or Clinic.objects.filter(phone=main_phone).first()

                if dup_fac:
                    skipped_count += 1
                    errors.append({
                        'record': idx,
                        'name': h_name,
                        'error': f"Facility '{h_name}' ({dup_fac.emirate or 'UAE'}) already exists in the system.",
                        'skipped': True
                    })
                    continue

                user = None
                if user_email:
                    if not User.objects.filter(email=user_email).exists():
                        user = User.objects.create_user(
                            email=user_email,
                            password=password,
                            role=UserRole.HOSPITAL,
                            name=mgr_name or h_name,
                        )
                    else:
                        user = User.objects.filter(email=user_email).first()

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

        created_count = 0
        skipped_count = 0
        errors = []
        created_doctors = []

        is_hosp = fac_type == 'hospital'

        for idx, rec in enumerate(records, 1):
            full_title_raw = (
                rec.get('displaytitlefullnameenglish', '').strip()
                or rec.get('doctorfullname', '').strip()
            )
            first_name = rec.get('firstname', '').strip()
            last_name = rec.get('lastname', '').strip()
            name_ar = rec.get('doctornamearabic', '').strip()

            if not full_title_raw and not first_name and not last_name:
                continue

            if full_title_raw:
                full_name = full_title_raw if full_title_raw.startswith('Dr.') else f"Dr. {full_title_raw}"
                full_name = re.sub(r'^(Dr\.\s*)+', 'Dr. ', full_name, flags=re.IGNORECASE).strip()
                if not first_name:
                    parts = full_title_raw.replace('Dr.', '').strip().split()
                    first_name = parts[0] if parts else 'Doctor'
                    last_name = " ".join(parts[1:]) if len(parts) > 1 else 'Specialist'
            else:
                full_name = f"Dr. {first_name} {last_name}".strip()

            gender = rec.get('gender', 'Male').strip().capitalize()
            if gender not in ['Male', 'Female', 'Other']:
                gender = 'Male'

            quals_raw = rec.get('qualificationsdegrees', '').strip() or rec.get('qualifications', '').strip()
            qualifications = [q.strip() for q in quals_raw.split(',') if q.strip()]

            specialty = (
                rec.get('speciality', '').strip()
                or rec.get('specialty', '').strip()
                or rec.get('department', '').strip()
                or 'General Medicine'
            )
            dept = rec.get('department', '').strip() or specialty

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
                    except:
                        exp_num = 5

            country_origin = rec.get('countryoforigin', '').strip() or 'United Arab Emirates'
            langs_raw = (
                rec.get('languagesspoken', '').strip()
                or rec.get('languagespoken', '').strip()
                or rec.get('languages', '').strip()
            )
            languages = [l.strip() for l in langs_raw.split(',') if l.strip()] or ['English', 'Arabic']

            dial_code = (
                rec.get('countrydialcode', '').strip()
                or rec.get('clinicdialcode', '').strip()
                or rec.get('countrycodearea971uae', '').strip()
                or '+971'
            )
            if not dial_code.startswith('+') or len(dial_code) > 16:
                dial_code = '+971'
            contact_number = rec.get('contactnumber', '').strip()
            email = rec.get('doctoremail', '').strip() or rec.get('email', '').strip()
            about = (
                rec.get('doctorprofilebiography', '').strip()
                or rec.get('doctorprofile', '').strip()
                or f"{full_name} is an experienced specialist at {facility.name}."
            )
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

            username = rec.get('usernameemail', '').strip() or rec.get('username', '').strip() or email or f"doc_{first_name.lower()}_{idx}"
            password = rec.get('password', '').strip() or 'Doctor@12345'

            try:
                # Check for shared generic facility emails (e.g. info@asterhospital.com, appointments@...)
                GENERIC_EMAIL_PREFIXES = {'info', 'contact', 'admin', 'support', 'help', 'reception', 'enquiry', 'enquiries', 'frontdesk', 'care', 'customercare', 'appointments', 'appointment'}
                is_generic_email = False
                if email and '@' in email:
                    local_part = email.split('@')[0].lower().strip()
                    if local_part in GENERIC_EMAIL_PREFIXES:
                        is_generic_email = True

                # Determine unique doctor login account email: prefer doctor's explicit username
                if username and '@' in username:
                    user_email = username.lower().strip()
                elif email and not is_generic_email:
                    user_email = email.lower().strip()
                elif username:
                    user_email = f"{username.lower().strip()}@meetadr.local"
                else:
                    safe_slug = re.sub(r'[^a-zA-Z0-9]', '_', full_name.lower()).strip('_')
                    user_email = f"doc_{safe_slug}_{idx}@meetadr.local"

                # De-duplication check: avoid creating duplicate doctors in facility
                # Only genuine duplicates: same doctor name (or unique personal account email)
                dup_doc = None
                if user_email and '@' in user_email and not user_email.endswith('@meetadr.local'):
                    dup_doc = Doctor.objects.filter(user__email__iexact=user_email).first()

                if not dup_doc:
                    dup_doc = Doctor.objects.filter(name__iexact=full_name, specialty__iexact=specialty).first()

                if not dup_doc:
                    dup_doc = Doctor.objects.filter(name__iexact=full_name).first()

                if dup_doc:
                    linked_new_facility = False
                    if is_hosp:
                        already_linked = (dup_doc.hospital_id == facility.id) or dup_doc.hospitals.filter(id=facility.id).exists()
                        if not already_linked:
                            dup_doc.hospitals.add(facility)
                            if not dup_doc.hospital:
                                dup_doc.hospital = facility
                                dup_doc.save(update_fields=['hospital'])
                            linked_new_facility = True
                    else:
                        already_linked = (dup_doc.clinic_id == facility.id) or dup_doc.clinics.filter(id=facility.id).exists()
                        if not already_linked:
                            dup_doc.clinics.add(facility)
                            if not dup_doc.clinic:
                                dup_doc.clinic = facility
                                dup_doc.save(update_fields=['clinic'])
                            linked_new_facility = True

                    if linked_new_facility:
                        created_count += 1
                        created_doctors.append({'id': str(dup_doc.id), 'name': dup_doc.name, 'specialty': dup_doc.specialty})
                        continue
                    else:
                        skipped_count += 1
                        errors.append({
                            'record': idx,
                            'name': full_name,
                            'error': f"Doctor '{full_name}' ({specialty}) is already affiliated with {facility.name}.",
                            'skipped': True
                        })
                        continue

                # User account
                user = None
                if user_email:
                    existing_user = User.objects.filter(email__iexact=user_email).first()
                    if not existing_user:
                        user = User.objects.create_user(
                            email=user_email,
                            password=password,
                            role=UserRole.DOCTOR,
                            name=full_name,
                        )
                    elif not hasattr(existing_user, 'doctor_profile'):
                        user = existing_user
                    else:
                        # Email collision with another doctor; assign unique local email
                        safe_slug = re.sub(r'[^a-zA-Z0-9]', '_', full_name.lower()).strip('_')
                        unique_email = f"doc_{safe_slug}_{uuid.uuid4().hex[:6]}@meetadr.local"
                        user = User.objects.create_user(
                            email=unique_email,
                            password=password,
                            role=UserRole.DOCTOR,
                            name=full_name,
                        )

                doc = Doctor.objects.create(
                    user=user,
                    name=full_name,
                    first_name=first_name,
                    last_name=last_name,
                    gender=gender,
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
                    hospital=facility if is_hosp else None,
                    clinic=facility if not is_hosp else None,
                    location=facility.location,
                    consultation_fee=Decimal('350.00'),
                    status=FacilityStatus.ACTIVE,
                )

                if is_hosp:
                    doc.hospitals.add(facility)
                else:
                    doc.clinics.add(facility)

                DoctorSchedule.objects.create(
                    doctor=doc,
                    available_days=['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'],
                    standard_slots=['09:00', '10:00', '11:00', '14:00', '15:00', '16:00'],
                )

                created_count += 1
                created_doctors.append({'id': str(doc.id), 'name': doc.name, 'specialty': doc.specialty})
            except Exception as e:
                raw_err = str(e).strip()
                if 'character varying' in raw_err or 'value too long' in raw_err:
                    clean_err = f"One of the text fields for doctor '{full_name}' exceeds maximum allowed length."
                elif 'unique constraint' in raw_err or 'duplicate key' in raw_err:
                    clean_err = f"A doctor account with email '{user_email or full_name}' already exists in the system."
                else:
                    clean_err = raw_err
                errors.append({'record': idx, 'name': full_name, 'error': clean_err, 'skipped': False})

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
