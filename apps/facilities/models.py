"""Hospital, Clinic, and Facility Department Models."""
import uuid
from django.db import models
from django.conf import settings

class FacilityStatus(models.TextChoices):
    ACTIVE = 'Active', 'Active'
    DEACTIVATED = 'Deactivated', 'Deactivated'

class Hospital(models.Model):
    """Accredited medical complex providing inpatient & multi-specialty care."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    admin_user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='hospital_facility'
    )
    name = models.CharField(max_length=255)
    name_ar = models.CharField(max_length=255, blank=True)
    photo = models.TextField(blank=True)
    location = models.CharField(max_length=128)
    address = models.TextField()
    address_ar = models.TextField(blank=True)
    phone = models.CharField(max_length=32)
    operating_hours = models.CharField(max_length=128)
    operating_hours_ar = models.CharField(max_length=128, blank=True)
    about = models.TextField()
    about_ar = models.TextField(blank=True)
    insurance_plans = models.TextField(blank=True, help_text='Comma-separated list of accepted insurance providers')
    google_maps_url = models.URLField(max_length=500, blank=True, help_text='Google Maps location URL for the hospital')
    country = models.CharField(max_length=128, default='UAE', blank=True)
    emirate = models.CharField(max_length=128, blank=True)
    area = models.CharField(max_length=128, blank=True)
    latitude = models.DecimalField(max_digits=11, decimal_places=7, null=True, blank=True)
    longitude = models.DecimalField(max_digits=11, decimal_places=7, null=True, blank=True)
    phone_dial_code = models.CharField(max_length=16, default='+971', blank=True)
    website = models.URLField(max_length=500, blank=True)
    logo = models.TextField(blank=True)
    facility_category = models.CharField(max_length=32, default='Hospital', blank=True)
    manager_name = models.CharField(max_length=128, blank=True)
    manager_phone = models.CharField(max_length=32, blank=True)
    manager_email = models.EmailField(blank=True)
    emergency_available = models.BooleanField(default=False)
    default_available_days = models.JSONField(
        default=list,
        blank=True,
        help_text="Default active weekdays for newly added doctors"
    )
    default_standard_slots = models.JSONField(
        default=list,
        blank=True,
        help_text="Default consultation intervals for newly added doctors"
    )
    status = models.CharField(
        max_length=16,
        choices=FacilityStatus.choices,
        default=FacilityStatus.ACTIVE,
        db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'meetadr_hospitals'
        verbose_name = 'Hospital'
        verbose_name_plural = 'Hospitals'

    def __str__(self):
        return f"{self.name} ({self.status})"

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        try:
            from apps.importers.storage_service import upload_base64_image_to_storage
            if (update_fields is None or 'photo' in update_fields) and self.photo and self.photo.startswith('data:image/'):
                self.photo = upload_base64_image_to_storage(
                    self.photo, name_hint=self.name or 'hospital', category='hospitals', max_dim=1200, quality=85
                )
            if (update_fields is None or 'logo' in update_fields) and self.logo and self.logo.startswith('data:image/'):
                self.logo = upload_base64_image_to_storage(
                    self.logo, name_hint=f"{self.name or 'hospital'}_logo", category='logos', max_dim=400, quality=88
                )
        except Exception:
            pass
        try:
            from apps.facilities.translation_service import auto_translate_facility
            auto_translate_facility(self)
        except Exception:
            pass
        super().save(*args, **kwargs)

class Clinic(models.Model):
    """Specialized outpatient medical center focusing on primary specialties."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    admin_user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='clinic_facility'
    )
    name = models.CharField(max_length=255)
    name_ar = models.CharField(max_length=255, blank=True)
    photo = models.TextField(blank=True)
    location = models.CharField(max_length=128)
    address = models.TextField()
    address_ar = models.TextField(blank=True)
    primary_specialty = models.CharField(max_length=128)
    phone = models.CharField(max_length=32)
    operating_hours = models.CharField(max_length=128)
    operating_hours_ar = models.CharField(max_length=128, blank=True)
    about = models.TextField()
    about_ar = models.TextField(blank=True)
    insurance_plans = models.TextField(blank=True, help_text='Comma-separated list of accepted insurance providers')
    google_maps_url = models.URLField(max_length=500, blank=True, help_text='Google Maps location URL for the clinic')
    country = models.CharField(max_length=128, default='UAE', blank=True)
    emirate = models.CharField(max_length=128, blank=True)
    area = models.CharField(max_length=128, blank=True)
    latitude = models.DecimalField(max_digits=11, decimal_places=7, null=True, blank=True)
    longitude = models.DecimalField(max_digits=11, decimal_places=7, null=True, blank=True)
    phone_dial_code = models.CharField(max_length=16, default='+971', blank=True)
    website = models.URLField(max_length=500, blank=True)
    logo = models.TextField(blank=True)
    facility_category = models.CharField(max_length=32, default='Clinic', blank=True)
    manager_name = models.CharField(max_length=128, blank=True)
    manager_phone = models.CharField(max_length=32, blank=True)
    manager_email = models.EmailField(blank=True)
    default_available_days = models.JSONField(
        default=list,
        blank=True,
        help_text="Default active weekdays for newly added doctors"
    )
    default_standard_slots = models.JSONField(
        default=list,
        blank=True,
        help_text="Default consultation intervals for newly added doctors"
    )
    status = models.CharField(
        max_length=16,
        choices=FacilityStatus.choices,
        default=FacilityStatus.ACTIVE,
        db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'meetadr_clinics'
        verbose_name = 'Clinic'
        verbose_name_plural = 'Clinics'

    def __str__(self):
        return f"{self.name} ({self.status})"

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        try:
            from apps.importers.storage_service import upload_base64_image_to_storage
            if (update_fields is None or 'photo' in update_fields) and self.photo and self.photo.startswith('data:image/'):
                self.photo = upload_base64_image_to_storage(
                    self.photo, name_hint=self.name or 'hospital', category='hospitals', max_dim=1200, quality=85
                )
            if (update_fields is None or 'logo' in update_fields) and self.logo and self.logo.startswith('data:image/'):
                self.logo = upload_base64_image_to_storage(
                    self.logo, name_hint=f"{self.name or 'hospital'}_logo", category='logos', max_dim=400, quality=88
                )
        except Exception:
            pass
        try:
            from apps.facilities.translation_service import auto_translate_facility
            auto_translate_facility(self)
        except Exception:
            pass
        super().save(*args, **kwargs)

class FacilityDepartment(models.Model):
    """Clinical department or medical division within a hospital."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    hospital = models.ForeignKey(
        Hospital,
        on_delete=models.CASCADE,
        related_name='departments'
    )
    name = models.CharField(max_length=128)
    head_of_department = models.CharField(max_length=255, blank=True)
    bed_capacity = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'meetadr_facility_departments'
        verbose_name = 'Facility Department'
        verbose_name_plural = 'Facility Departments'

    def __str__(self):
        return f"{self.hospital.name} - {self.name}"
