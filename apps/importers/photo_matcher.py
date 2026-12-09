"""
Deterministic, mismatch-safe doctor photo matcher.

Matches uploaded doctor photos (in Supabase Photo Manage or ZIP archives)
against doctor records without risking false-positive cross-doctor swaps.
"""
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

TITLE_TOKENS: Set[str] = {'dr', 'prof', 'mr', 'mrs', 'ms', 'miss'}

MALE_TITLES: Set[str] = {'mr'}
FEMALE_TITLES: Set[str] = {'ms', 'mrs', 'miss'}

FACILITY_KEYWORDS: Set[str] = {
    'hospital', 'hospitals', 'clinic', 'clinics', 'medical', 'center', 'centre',
    'healthcare', 'health', 'speciality', 'specialty', 'specialist', 'royal',
    'orthopaedics', 'orthopedics', 'spine', 'women', 'children', 'cedars',
    'aster', 'medcare', 'zulekha', 'canadian', 'nmc', 'burjeel', 'medeor',
    'mediclinic', 'thumbay', 'prime', 'emirates', 'valiant', 'cleveland',
    'sharjah', 'dubai', 'abudhabi', 'ajman', 'fujairah', 'mankhool', 'qusais',
    'jebel', 'jabel', 'safa', 'barsha', 'deira', 'karama', 'nahda', 'jumeirah',
    'dha', 'mohap',
}

BRAND_KEYWORDS: Set[str] = {
    'aster', 'medcare', 'zulekha', 'canadian', 'nmc', 'burjeel', 'medeor',
    'mediclinic', 'thumbay', 'prime', 'emirates', 'valiant', 'cleveland',
}

FORMAT_PRIORITY: Dict[str, int] = {
    '.webp': 5,
    '.png': 2,
    '.jpg': 1,
    '.jpeg': 1,
}


def tokenize(value: str) -> List[str]:
    """Split text into lowercase alphanumeric tokens."""
    if not value:
        return []
    return [t for t in re.split(r'[^a-z0-9]+', str(value).lower()) if t]


def strip_titles(tokens: List[str]) -> Tuple[Optional[str], List[str]]:
    """
    Remove leading honorific titles (Dr., Prof., Mr., Ms., etc.) and return
    (first_title, remaining_tokens). Also strips repeated titles inside doubled names.
    """
    if not tokens:
        return None, []
    first_title = tokens[0] if tokens[0] in TITLE_TOKENS else None
    i = 0
    while i < len(tokens) and tokens[i] in TITLE_TOKENS:
        i += 1
    core = [t for idx, t in enumerate(tokens[i:]) if not (t in TITLE_TOKENS and idx > 0)]
    return first_title, core


def collapse_duplicate_tokens(tokens: List[str]) -> List[str]:
    """
    Collapse accidental Excel duplication like:
    - ['sudarshan', 'bhandary', 'bhandary'] -> ['sudarshan', 'bhandary']
    - ['omar', 'hashim', 'omar', 'hashim'] -> ['omar', 'hashim']
    """
    if len(tokens) >= 4 and len(tokens) % 2 == 0:
        half = len(tokens) // 2
        if tokens[:half] == tokens[half:]:
            tokens = tokens[:half]
    collapsed: List[str] = []
    for tok in tokens:
        if collapsed and tok == collapsed[-1]:
            continue
        collapsed.append(tok)
    return collapsed


def _titles_compatible(doc_title: Optional[str], file_title: Optional[str]) -> bool:
    if not doc_title or not file_title:
        return True
    if doc_title in MALE_TITLES and file_title in FEMALE_TITLES:
        return False
    if doc_title in FEMALE_TITLES and file_title in MALE_TITLES:
        return False
    return True


def _facility_tokens(facility_text: str) -> Set[str]:
    return set(tokenize(facility_text)) - {'the', 'and', 'of', 'in', 'at', 'al'}


def _suffix_matches_facility(
    suffix_tokens: List[str],
    doc_facility_tokens: Set[str],
    known_facility_tokens: Set[str],
) -> Tuple[bool, int]:
    """
    Verify that trailing tokens after a doctor's name are a facility/location suffix,
    not another person's surname, and have no conflicting hospital brand.
    Returns (is_valid, overlap_bonus).
    """
    if not suffix_tokens:
        return True, 0

    suffix_set = set(suffix_tokens)
    overlap_doc = suffix_set & doc_facility_tokens

    # Conflict check: if filename explicitly names a different hospital chain
    # than the doctor's assigned facility, reject to prevent mismatches.
    if doc_facility_tokens:
        file_brands = suffix_set & BRAND_KEYWORDS
        doc_brands = doc_facility_tokens & BRAND_KEYWORDS
        if file_brands and doc_brands and not (file_brands & doc_brands):
            return False, 0

    if overlap_doc:
        return True, len(overlap_doc) * 20

    # Allow if trailing tokens clearly contain hospital/facility/city keywords
    if suffix_set & FACILITY_KEYWORDS:
        return True, 0
    if known_facility_tokens and len(suffix_set & known_facility_tokens) >= 2:
        return True, 0

    return False, 0


class PhotoMatchIndex:
    """In-memory index over photo items for fast, mismatch-safe doctor matching."""

    def __init__(
        self,
        photo_items: Iterable[Dict[str, Any]],
        known_facility_names: Iterable[str] = (),
    ):
        self.items: List[Dict[str, Any]] = []
        self.by_exact_full: Dict[str, List[int]] = {}
        self.by_exact_core: Dict[str, List[int]] = {}
        self.by_prefix_pair: Dict[Tuple[str, str], List[int]] = {}
        self.known_facility_tokens: Set[str] = set()

        for fname in known_facility_names:
            self.known_facility_tokens.update(_facility_tokens(fname))

        for raw in photo_items:
            name = (raw.get('name') or '').strip()
            if not name:
                continue
            stem, ext = os.path.splitext(name)
            ext_lower = ext.lower()
            raw_tokens = tokenize(stem)
            if not raw_tokens:
                continue
            title, core_tokens = strip_titles(raw_tokens)
            collapsed_core = collapse_duplicate_tokens(core_tokens)

            entry = {
                'raw': raw,
                'name': name,
                'stem': stem,
                'ext': ext_lower,
                'format_score': FORMAT_PRIORITY.get(ext_lower, 0),
                'raw_tokens': raw_tokens,
                'full_key': ''.join(raw_tokens),
                'title': title,
                'core_tokens': core_tokens,
                'core_key': ''.join(core_tokens),
                'collapsed_core': collapsed_core,
                'collapsed_core_key': ''.join(collapsed_core),
            }
            idx = len(self.items)
            self.items.append(entry)

            self.by_exact_full.setdefault(entry['full_key'], []).append(idx)
            full_name_key = ''.join(tokenize(name))
            if full_name_key and full_name_key != entry['full_key']:
                self.by_exact_full.setdefault(full_name_key, []).append(idx)

            if entry['core_key']:
                self.by_exact_core.setdefault(entry['core_key'], []).append(idx)
            if entry['collapsed_core_key'] and entry['collapsed_core_key'] != entry['core_key']:
                self.by_exact_core.setdefault(entry['collapsed_core_key'], []).append(idx)

            if len(core_tokens) >= 2:
                self.by_prefix_pair.setdefault((core_tokens[0], core_tokens[1]), []).append(idx)

    def match_doctor(
        self,
        full_name: str,
        facility_text: str = '',
        photo_field: str = '',
        doctor_id: str = '',
    ) -> Optional[Dict[str, Any]]:
        """
        Return the best matching photo item dict (`raw`), or None if no confident match exists.
        """
        best_score = -1
        best_item: Optional[Dict[str, Any]] = None

        def consider(idx: int, score: int):
            nonlocal best_score, best_item
            entry = self.items[idx]
            total = score * 10 + entry['format_score']
            if total > best_score:
                best_score = total
                best_item = entry['raw']

        # 1. Explicit photo filename / URL field match
        if photo_field:
            pf_name = os.path.basename(photo_field.strip())
            pf_stem, _ = os.path.splitext(pf_name)
            for key in {''.join(tokenize(pf_name)), ''.join(tokenize(pf_stem))}:
                if key:
                    for idx in self.by_exact_full.get(key, ()):
                        consider(idx, 1000)
            if best_item is not None:
                return best_item

        # 2. Doctor ID match
        if doctor_id:
            id_key = ''.join(tokenize(doctor_id))
            if id_key:
                for idx in self.by_exact_full.get(id_key, ()):
                    consider(idx, 950)
                for idx in self.by_exact_core.get(id_key, ()):
                    consider(idx, 940)
            if best_item is not None:
                return best_item

        # 3. Name-based matching
        doc_raw_tokens = tokenize(full_name)
        if not doc_raw_tokens:
            return None

        doc_title, doc_core = strip_titles(doc_raw_tokens)
        if not doc_core:
            return None

        doc_full_key = ''.join(doc_raw_tokens)
        doc_core_key = ''.join(doc_core)
        doc_collapsed_core = collapse_duplicate_tokens(doc_core)
        doc_collapsed_key = ''.join(doc_collapsed_core)
        doc_fac_tokens = _facility_tokens(facility_text)

        # 3a. Exact full match (including title)
        for idx in self.by_exact_full.get(doc_full_key, ()):
            consider(idx, 900)

        # 3b. Exact core match (titles stripped, same length/tokens)
        for idx in self.by_exact_core.get(doc_core_key, ()):
            entry = self.items[idx]
            if _titles_compatible(doc_title, entry['title']):
                consider(idx, 860 if entry['title'] == doc_title else 840)

        # 3c. Collapsed duplicate-token exact match
        if doc_collapsed_key != doc_core_key:
            for idx in self.by_exact_core.get(doc_collapsed_key, ()):
                entry = self.items[idx]
                if _titles_compatible(doc_title, entry['title']):
                    consider(idx, 800)

        if best_item is not None:
            return best_item

        # 3d. Token-prefix + verified facility suffix match (e.g. Dr_Pratap_K_R_ASTER_HOSPITAL_MANKHOOL.png)
        for core_variant, base_score in (
            (doc_core, 600),
            (doc_collapsed_core, 560),
        ):
            if len(core_variant) < 2:
                continue
            cand_indices = self.by_prefix_pair.get((core_variant[0], core_variant[1]), ())
            n_len = len(core_variant)
            for idx in cand_indices:
                entry = self.items[idx]
                if not _titles_compatible(doc_title, entry['title']):
                    continue
                if entry['core_tokens'][:n_len] != core_variant:
                    continue
                suffix = entry['core_tokens'][n_len:]
                ok, bonus = _suffix_matches_facility(suffix, doc_fac_tokens, self.known_facility_tokens)
                if ok:
                    consider(idx, base_score + bonus)
            if best_item is not None:
                break

        return best_item


def match_and_link_doctors(
    photo_items: Iterable[Dict[str, Any]],
    overwrite_existing: bool = False,
) -> Dict[str, Any]:
    """
    Match a set of Supabase photo items (`[{'name': ..., 'url': ...}]`) against
    Doctor records in PostgreSQL and update `Doctor.photo` safely.

    Only updates doctors with empty `photo` unless `overwrite_existing=True` (in
    which case it only updates when a photo URL is still blank or points to the
    same photo stem).
    """
    from apps.doctors.models import Doctor
    from apps.facilities.models import Hospital, Clinic

    photo_list = [p for p in (photo_items or []) if p and p.get('name') and p.get('url')]
    if not photo_list:
        return {'matched_count': 0, 'updated_doctors': []}

    known_facilities = list(Hospital.objects.values_list('name', flat=True)) + list(
        Clinic.objects.values_list('name', flat=True)
    )
    index = PhotoMatchIndex(photo_list, known_facility_names=known_facilities)

    doctors = list(
        Doctor.objects.select_related('hospital', 'clinic').only(
            'id', 'name', 'photo',
            'hospital__name', 'hospital__location', 'hospital__area',
            'clinic__name', 'clinic__location', 'clinic__area',
        )
    )

    to_update = []
    updated_info = []
    for doc in doctors:
        current_photo = (doc.photo or '').strip()
        if current_photo and not overwrite_existing:
            continue

        fac_parts = []
        if doc.hospital:
            fac_parts.extend([doc.hospital.name or '', doc.hospital.location or '', getattr(doc.hospital, 'area', '') or ''])
        if doc.clinic:
            fac_parts.extend([doc.clinic.name or '', doc.clinic.location or '', getattr(doc.clinic, 'area', '') or ''])
        fac_text = ' '.join(p for p in fac_parts if p)

        matched = index.match_doctor(full_name=doc.name, facility_text=fac_text)
        if not matched:
            continue

        new_url = matched['url']
        if current_photo:
            # Even with overwrite_existing=True, avoid overwriting unrelated custom URLs
            cur_stem = os.path.splitext(os.path.basename(current_photo))[0]
            new_stem = os.path.splitext(matched['name'])[0]
            if ''.join(tokenize(cur_stem)) != ''.join(tokenize(new_stem)):
                continue
        if new_url and new_url != current_photo:
            doc.photo = new_url
            to_update.append(doc)
            updated_info.append({
                'doctor_id': str(doc.id),
                'doctor_name': doc.name,
                'photo_url': new_url,
                'filename': matched['name'],
            })

    if to_update:
        Doctor.objects.bulk_update(to_update, ['photo'], batch_size=200)

    return {
        'matched_count': len(to_update),
        'updated_doctors': updated_info,
    }


FACILITY_MEDIA_SUFFIX_RE = re.compile(r'(?:_(?:photo|logo|banner|cover|icon))?(?:_[a-f0-9]{6,12})?$', re.I)
FACILITY_NOISE_TOKENS: Set[str] = {'photo', 'logo', 'banner', 'cover', 'icon', 'image', 'img'}
GENERIC_FACILITY_SUFFIX_TOKENS: Set[str] = {'uae', 'branch', 'main', 'hospital', 'clinic', 'center', 'centre'}


def _clean_facility_stem(stem: str) -> str:
    cleaned = FACILITY_MEDIA_SUFFIX_RE.sub('', stem or '')
    return cleaned or (stem or '')


class FacilityPhotoMatchIndex:
    """Mismatch-safe matcher for facility photos and logos (with branch disambiguation)."""

    def __init__(self, photo_items: Iterable[Dict[str, Any]]):
        self.items: List[Dict[str, Any]] = []
        self.by_exact_full: Dict[str, List[int]] = {}
        self.by_clean_core: Dict[str, List[int]] = {}
        self.by_prefix_first: Dict[str, List[int]] = {}

        for raw in photo_items:
            name = (raw.get('name') or '').strip()
            if not name:
                continue
            stem, ext = os.path.splitext(name)
            ext_lower = ext.lower()
            raw_tokens = tokenize(stem)
            if not raw_tokens:
                continue

            cleaned_stem = _clean_facility_stem(stem)
            clean_tokens = tokenize(cleaned_stem)
            while clean_tokens and clean_tokens[-1] in FACILITY_NOISE_TOKENS:
                clean_tokens.pop()
            if not clean_tokens:
                clean_tokens = raw_tokens

            entry = {
                'raw': raw,
                'name': name,
                'ext': ext_lower,
                'format_score': FORMAT_PRIORITY.get(ext_lower, 0),
                'raw_key': ''.join(raw_tokens),
                'clean_tokens': clean_tokens,
                'clean_key': ''.join(clean_tokens),
            }
            idx = len(self.items)
            self.items.append(entry)

            self.by_exact_full.setdefault(entry['raw_key'], []).append(idx)
            full_name_key = ''.join(tokenize(name))
            if full_name_key and full_name_key != entry['raw_key']:
                self.by_exact_full.setdefault(full_name_key, []).append(idx)

            if entry['clean_key']:
                self.by_clean_core.setdefault(entry['clean_key'], []).append(idx)
            self.by_prefix_first.setdefault(clean_tokens[0], []).append(idx)

    def match_facility(
        self,
        facility_name: str,
        location_text: str = '',
        photo_field: str = '',
        is_duplicate_name: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Return best matching photo/logo item for a Hospital or Clinic, or None
        when uncertain/ambiguous across branches.
        """
        best_score = -1
        best_item: Optional[Dict[str, Any]] = None

        def consider(idx: int, score: int):
            nonlocal best_score, best_item
            entry = self.items[idx]
            total = score * 10 + entry['format_score']
            if total > best_score:
                best_score = total
                best_item = entry['raw']

        # 1. Explicit filename/stem in Excel field
        if photo_field:
            pf_name = os.path.basename(photo_field.strip())
            pf_stem, _ = os.path.splitext(pf_name)
            for key in {''.join(tokenize(pf_name)), ''.join(tokenize(pf_stem))}:
                if key:
                    for idx in self.by_exact_full.get(key, ()):
                        consider(idx, 1000)
                    for idx in self.by_clean_core.get(key, ()):
                        consider(idx, 980)
            if best_item is not None:
                return best_item

        name_tokens = tokenize(facility_name)
        if not name_tokens:
            return None

        loc_tokens = _facility_tokens(location_text)
        full_fac_tokens = set(name_tokens) | loc_tokens
        name_key = ''.join(name_tokens)

        # 2. Exact match on facility name (skip if multiple distinct branches share the identical name without branch tokens)
        if not is_duplicate_name:
            for idx in self.by_clean_core.get(name_key, ()):
                consider(idx, 900)
            if best_item is not None:
                return best_item

        # 3. Exact match on facility name + location/area tokens (e.g. ASTER HOSPITAL + Mankhool)
        n_len = len(name_tokens)
        if n_len >= 2:
            for idx in self.by_prefix_first.get(name_tokens[0], ()):
                entry = self.items[idx]
                c_tokens = entry['clean_tokens']
                if len(c_tokens) < n_len or c_tokens[:n_len] != name_tokens:
                    continue
                suffix = c_tokens[n_len:]
                if not suffix:
                    if not is_duplicate_name:
                        consider(idx, 880)
                    continue

                suffix_set = set(suffix)
                meaningful_suffix = suffix_set - GENERIC_FACILITY_SUFFIX_TOKENS - {'al'}
                overlap = meaningful_suffix & loc_tokens
                # Require branch/location overlap when suffix introduces location/branch words
                if meaningful_suffix and meaningful_suffix.issubset(full_fac_tokens):
                    consider(idx, 820 + len(overlap) * 20)
                elif overlap and meaningful_suffix == overlap:
                    consider(idx, 800 + len(overlap) * 20)

        return best_item


def match_and_link_facilities(
    photo_items: Iterable[Dict[str, Any]],
    category: str = 'hospitals',
    overwrite_existing: bool = False,
) -> Dict[str, Any]:
    """
    Match uploaded Supabase photos ('hospitals') or logos ('logos') against
    Hospital and Clinic records safely without branch mismatches.
    """
    from apps.facilities.models import Hospital, Clinic

    clean_cat = (category or 'hospitals').strip().lower()
    if clean_cat not in ('hospitals', 'logos'):
        return {'matched_count': 0, 'updated_facilities': []}

    field_name = 'logo' if clean_cat == 'logos' else 'photo'
    photo_list = [p for p in (photo_items or []) if p and p.get('name') and p.get('url')]
    if not photo_list:
        return {'matched_count': 0, 'updated_facilities': []}

    index = FacilityPhotoMatchIndex(photo_list)

    hospitals = list(Hospital.objects.only('id', 'name', 'location', 'area', 'emirate', field_name))
    clinics = list(Clinic.objects.only('id', 'name', 'location', 'area', 'emirate', field_name))
    all_records = [('hospital', h) for h in hospitals] + [('clinic', c) for c in clinics]

    name_counts: Dict[str, int] = {}
    for _, fac in all_records:
        key = ''.join(tokenize(fac.name))
        if key:
            name_counts[key] = name_counts.get(key, 0) + 1

    hosp_updates = []
    clinic_updates = []
    updated_info = []

    for ftype, fac in all_records:
        current_val = (getattr(fac, field_name, '') or '').strip()
        if current_val and not overwrite_existing:
            continue

        loc_text = ' '.join(p for p in [fac.location or '', getattr(fac, 'area', '') or '', getattr(fac, 'emirate', '') or ''] if p)
        is_dup = name_counts.get(''.join(tokenize(fac.name)), 1) > 1

        matched = index.match_facility(
            facility_name=fac.name,
            location_text=loc_text,
            is_duplicate_name=is_dup,
        )
        if not matched:
            continue

        new_url = matched['url']
        if current_val:
            cur_stem = _clean_facility_stem(os.path.splitext(os.path.basename(current_val))[0])
            new_stem = _clean_facility_stem(os.path.splitext(matched['name'])[0])
            if ''.join(tokenize(cur_stem)) != ''.join(tokenize(new_stem)):
                continue

        if new_url and new_url != current_val:
            setattr(fac, field_name, new_url)
            if ftype == 'hospital':
                hosp_updates.append(fac)
            else:
                clinic_updates.append(fac)
            updated_info.append({
                'facility_id': str(fac.id),
                'facility_type': ftype,
                'facility_name': fac.name,
                'field': field_name,
                'url': new_url,
                'filename': matched['name'],
            })

    if hosp_updates:
        Hospital.objects.bulk_update(hosp_updates, [field_name], batch_size=100)
    if clinic_updates:
        Clinic.objects.bulk_update(clinic_updates, [field_name], batch_size=100)

    return {
        'matched_count': len(updated_info),
        'updated_facilities': updated_info,
    }
