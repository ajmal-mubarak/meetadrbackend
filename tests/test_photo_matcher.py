import unittest
from apps.importers.photo_matcher import PhotoMatchIndex, FacilityPhotoMatchIndex


class FacilityPhotoMatchIndexTests(unittest.TestCase):
    def setUp(self):
        self.photos = [
            {'name': 'Canadian_Specialist_Hospital_photo_20b0c089.webp', 'url': 'https://cdn/hospitals/canadian.webp'},
            {'name': 'Aster_Hospital_Mankhool_logo.webp', 'url': 'https://cdn/logos/aster_mankhool.webp'},
            {'name': 'ASTER_HOSPITAL_photo_1111aaaa.webp', 'url': 'https://cdn/hospitals/aster_generic.webp'},
            {'name': 'Medcare_Hospital-_Al_Safa_logo_eeaec95a.webp', 'url': 'https://cdn/logos/medcare_safa.webp'},
        ]
        self.index = FacilityPhotoMatchIndex(self.photos)

    def test_matches_exact_facility_name_stripping_upload_tag(self):
        hit = self.index.match_facility('Canadian Specialist Hospital', location_text='Dubai - Abu Hail')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['name'], 'Canadian_Specialist_Hospital_photo_20b0c089.webp')

    def test_matches_branch_logo_and_disambiguates_duplicate_chain_names(self):
        hit_mankhool = self.index.match_facility(
            'Aster Hospital Mankhool',
            location_text='Dubai - Al Mankhool',
            is_duplicate_name=False,
        )
        self.assertEqual(hit_mankhool['name'], 'Aster_Hospital_Mankhool_logo.webp')

        # Duplicate chain name 'ASTER HOSPITAL' at Al Qusais must NOT match Mankhool logo or generic unbranched file
        self.assertIsNone(
            self.index.match_facility('ASTER HOSPITAL', location_text='Dubai - Al Qusais', is_duplicate_name=True)
        )

    def test_rejects_mismatched_branch(self):
        self.assertIsNone(
            self.index.match_facility('Sharjah - Medcare Hospital', location_text='Sharjah')
        )


class PhotoMatchIndexTests(unittest.TestCase):
    def setUp(self):
        self.photos = [
            {'name': 'Ms_Melanie_Dsouza.webp', 'url': 'https://cdn/doctors/Ms_Melanie_Dsouza.webp'},
            {'name': 'Dr_Yamen_Elmuganni.webp', 'url': 'https://cdn/doctors/Dr_Yamen_Elmuganni.webp'},
            {'name': 'Dr_Yamen_Elmuganni.png', 'url': 'https://cdn/doctors/Dr_Yamen_Elmuganni.png'},
            {
                'name': 'Dr_Pratap_K_R_ASTER_HOSPITAL_MANKHOOL.png',
                'url': 'https://cdn/doctors/Dr_Pratap_K_R_ASTER_HOSPITAL_MANKHOOL.png',
            },
            {
                'name': 'Dr_Chelladurai_Pandian_Hariharan_ASTER_HOSPITAL_AL_QUSAIS.png',
                'url': 'https://cdn/doctors/Dr_Chelladurai_Pandian_Hariharan_ASTER_HOSPITAL_AL_QUSAIS.png',
            },
            {
                'name': 'Dr_Chelladurai_Pandian_Hariharan_ASTER_HOSPITAL_MANKHOOL.png',
                'url': 'https://cdn/doctors/Dr_Chelladurai_Pandian_Hariharan_ASTER_HOSPITAL_MANKHOOL.png',
            },
            {'name': 'Dr_Ali_Khan.png', 'url': 'https://cdn/doctors/Dr_Ali_Khan.png'},
            {'name': 'Dr_Alina_Smith.png', 'url': 'https://cdn/doctors/Dr_Alina_Smith.png'},
            {'name': 'Mr_Sam_Mathew.png', 'url': 'https://cdn/doctors/Mr_Sam_Mathew.png'},
        ]
        self.index = PhotoMatchIndex(
            self.photos,
            known_facility_names=['ASTER HOSPITAL', 'Medcare Hospital Sharjah'],
        )

    def test_prefers_webp_over_png_on_exact_match(self):
        hit = self.index.match_doctor('Dr. Yamen Elmuganni')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['name'], 'Dr_Yamen_Elmuganni.webp')

    def test_matches_title_and_facility_suffix(self):
        hit1 = self.index.match_doctor('Ms. Melanie Dsouza')
        self.assertEqual(hit1['name'], 'Ms_Melanie_Dsouza.webp')

        hit2 = self.index.match_doctor('Dr. Pratap K R', facility_text='ASTER HOSPITAL Dubai - Mankhool')
        self.assertEqual(hit2['name'], 'Dr_Pratap_K_R_ASTER_HOSPITAL_MANKHOOL.png')

    def test_disambiguates_branch_photos_by_facility_location(self):
        qusais = self.index.match_doctor(
            'Dr. Chelladurai Pandian Hariharan',
            facility_text='ASTER HOSPITAL Dubai - Al Qusais',
        )
        mankhool = self.index.match_doctor(
            'Dr. Chelladurai Pandian Hariharan',
            facility_text='ASTER HOSPITAL Dubai - Mankhool',
        )
        self.assertEqual(
            qusais['name'],
            'Dr_Chelladurai_Pandian_Hariharan_ASTER_HOSPITAL_AL_QUSAIS.png',
        )
        self.assertEqual(
            mankhool['name'],
            'Dr_Chelladurai_Pandian_Hariharan_ASTER_HOSPITAL_MANKHOOL.png',
        )

    def test_rejects_false_positive_partial_and_brand_conflicts(self):
        # Single-token or different surname must never mismatch Dr_Ali_Khan
        self.assertIsNone(self.index.match_doctor('Dr. Ali'))
        self.assertIsNone(self.index.match_doctor('Dr. Ali Hassan'))
        # Conflicting hospital chain must not steal another chain's suffix photo
        self.assertIsNone(
            self.index.match_doctor('Dr. Pratap K R', facility_text='Medcare Hospital Sharjah')
        )
        # Conflicting gender honorific must not match
        self.assertIsNone(self.index.match_doctor('Ms. Sam Mathew'))


if __name__ == '__main__':
    unittest.main()
