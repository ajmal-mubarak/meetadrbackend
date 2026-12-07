"""Doctor and Doctor Schedule Models."""
import uuid
from django.db import models
from django.conf import settings
from apps.facilities.models import Hospital, Clinic, FacilityStatus

class Doctor(models.Model):
    """Accredited medical doctor affiliated with a Hospital OR Clinic."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='doctor_profile'
    )
    name = models.CharField(max_length=255)
    name_ar = models.CharField(max_length=255, blank=True)
    first_name = models.CharField(max_length=128, blank=True)
    last_name = models.CharField(max_length=128, blank=True)
    gender = models.CharField(max_length=16, blank=True)
    department = models.CharField(max_length=128, blank=True)
    qualifications = models.JSONField(default=list, blank=True)
    country_of_origin = models.CharField(max_length=128, blank=True)
    languages = models.JSONField(default=list, blank=True)
    phone_dial_code = models.CharField(max_length=16, default='+971', blank=True)
    contact_number = models.CharField(max_length=32, blank=True)
    email = models.EmailField(blank=True)
    photo = models.TextField(blank=True)
    specialty = models.CharField(max_length=128, db_index=True)
    special_interests = models.JSONField(default=list, blank=True)
    experience_years = models.PositiveIntegerField(default=0)
    experience_text = models.CharField(max_length=64, blank=True)
    experience_text_ar = models.CharField(max_length=64, blank=True)
    hospital = models.ForeignKey(
        Hospital,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='doctors'
    )
    clinic = models.ForeignKey(
        Clinic,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='doctors'
    )
    hospitals = models.ManyToManyField(
        Hospital,
        blank=True,
        related_name='affiliated_doctors',
        help_text="All hospitals where this doctor practices."
    )
    clinics = models.ManyToManyField(
        Clinic,
        blank=True,
        related_name='affiliated_doctors',
        help_text="All clinics where this doctor practices."
    )
    location = models.CharField(max_length=128)
    about = models.TextField(blank=True)
    about_ar = models.TextField(blank=True)
    education = models.CharField(max_length=255, blank=True)
    consultation_fee = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True
    )
    rating = models.DecimalField(max_digits=3, decimal_places=2, default=0.00)
    review_count = models.PositiveIntegerField(default=0)
    status = models.CharField(
        max_length=16,
        choices=FacilityStatus.choices,
        default=FacilityStatus.ACTIVE,
        db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'meetadr_doctors'
        verbose_name = 'Doctor'
        verbose_name_plural = 'Doctors'
        constraints = [
            # Doctor cannot belong to both Hospital and Clinic simultaneously
            models.CheckConstraint(
                check=(
                    models.Q(hospital__isnull=True) |
                    models.Q(clinic__isnull=True)
                ),
                name='doctor_cannot_belong_to_both_hospital_and_clinic'
            )
        ]

    def get_all_hospitals(self):
        """Returns all hospitals affiliated with this doctor, including primary."""
        ids = list(self.hospitals.values_list('id', flat=True))
        if self.hospital_id and self.hospital_id not in ids:
            ids.append(self.hospital_id)
        return Hospital.objects.filter(id__in=ids)

    def get_all_clinics(self):
        """Returns all clinics affiliated with this doctor, including primary."""
        ids = list(self.clinics.values_list('id', flat=True))
        if self.clinic_id and self.clinic_id not in ids:
            ids.append(self.clinic_id)
        return Clinic.objects.filter(id__in=ids)

    def clean(self):
        super().clean()
        if self.hospital_id and self.clinic_id:
            from django.core.exceptions import ValidationError
            raise ValidationError(
                "A doctor cannot belong to both a Hospital and a Clinic simultaneously."
            )


    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        try:
            from apps.importers.storage_service import upload_base64_image_to_storage
            if (update_fields is None or 'photo' in update_fields) and self.photo and self.photo.startswith('data:image/'):
                self.photo = upload_base64_image_to_storage(
                    self.photo, name_hint=self.name or 'doctor', category='doctors', max_dim=800, quality=85
                )
        except Exception:
            pass
        super().save(*args, **kwargs)

    def __str__(self):
        facility = self.hospital.name if self.hospital else (self.clinic.name if self.clinic else 'Unassigned')
        return f"Dr. {self.name} ({self.specialty} @ {facility})"

class DoctorSchedule(models.Model):
    """Practicing days and standard consultation time slot availability for a doctor."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    doctor = models.OneToOneField(
        Doctor,
        on_delete=models.CASCADE,
        related_name='schedule'
    )
    available_days = models.JSONField(
        default=list,
        help_text="List of active weekdays, e.g. ['Monday', 'Tuesday', 'Wednesday']"
    )
    standard_slots = models.JSONField(
        default=list,
        help_text="List of active consultation intervals, e.g. ['09:00 - 09:30', '09:30 - 10:00']"
    )
    slot_duration_minutes = models.PositiveIntegerField(default=30)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'meetadr_doctor_schedules'
        verbose_name = 'Doctor Schedule'
        verbose_name_plural = 'Doctor Schedules'

    def __str__(self):
        return f"Schedule for {self.doctor.name}"


class BulkDoctorImportJob(models.Model):
    """Tracks background bulk doctor imports with Excel + ZIP headshots."""
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('validating', 'Validating'),
        ('preview_ready', 'Preview Ready'),
        ('importing', 'Importing'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    hospital = models.ForeignKey(
        Hospital,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='doctor_import_jobs'
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='doctor_import_jobs'
    )
    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default='pending', db_index=True)
    total_records = models.PositiveIntegerField(default=0)
    processed_records = models.PositiveIntegerField(default=0)
    successful_records = models.PositiveIntegerField(default=0)
    failed_records = models.PositiveIntegerField(default=0)
    skipped_records = models.PositiveIntegerField(default=0)
    matched_photos = models.PositiveIntegerField(default=0)
    missing_photos = models.PositiveIntegerField(default=0)
    unused_photos = models.PositiveIntegerField(default=0)
    preview_data = models.JSONField(default=dict, blank=True)
    error_log = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'meetadr_doctor_import_jobs'
        ordering = ['-created_at']
        verbose_name = 'Bulk Doctor Import Job'
        verbose_name_plural = 'Bulk Doctor Import Jobs'

    def __str__(self):
        return f"ImportJob {self.id} ({self.status}) - {self.processed_records}/{self.total_records}"

