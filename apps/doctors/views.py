"""Doctor Directory, Filtering, and Slot Availability Views."""
import uuid
from datetime import datetime, date
from django.db.models import Exists, OuterRef, Q
from rest_framework import generics, views, status
from rest_framework.response import Response
from rest_framework.permissions import AllowAny
from rest_framework.exceptions import NotFound, ValidationError
from apps.doctors.models import Doctor, DoctorSchedule
from apps.facilities.models import FacilityStatus
from apps.appointments.models import Appointment, AppointmentStatus, DoctorReview
from apps.doctors.serializers import (
    DoctorListSerializer,
    DoctorDetailSerializer,
    DoctorPublicReviewSerializer,
    optimize_doctor_list_queryset,
)
from rest_framework.pagination import PageNumberPagination


class DoctorReviewPagination(PageNumberPagination):
    """Public reviews pagination: default 10, max 50."""
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 50


class DoctorPublicReviewListView(generics.ListAPIView):
    """
    Public, read-only list of verified patient reviews for an active doctor.
    Enforces active doctor and active facility discovery rules.
    Guarantees strict reviewer anonymity.
    """
    permission_classes = [AllowAny]
    serializer_class = DoctorPublicReviewSerializer
    pagination_class = DoctorReviewPagination

    def get_queryset(self):
        doctor_id = self.kwargs.get('pk')
        try:
            valid_uuid = uuid.UUID(str(doctor_id))
        except (ValueError, TypeError):
            raise NotFound("Doctor not found or not active.")

        doctor = Doctor.objects.filter(
            id=valid_uuid,
            status=FacilityStatus.ACTIVE
        ).filter(
            Q(hospital__isnull=False, hospital__status=FacilityStatus.ACTIVE) |
            Q(clinic__isnull=False, clinic__status=FacilityStatus.ACTIVE)
        ).first()

        if not doctor:
            raise NotFound("Doctor not found or not active.")

        return DoctorReview.objects.filter(doctor=doctor).order_by('-created_at')


class DoctorListView(generics.ListAPIView):
    """
    Public directory of accredited doctors with multi-parameter faceted filtering.
    Filters: specialty, location, hospital, clinic, practicing day, rating, search keyword.
    """
    permission_classes = [AllowAny]
    serializer_class = DoctorListSerializer

    def get_queryset(self):
        # Strict security constraint: only active doctors affiliated with active facilities
        # Use Exists() subqueries instead of M2M joins + DISTINCT to avoid sorting wide photo/text columns.
        active_hosp_m2m = Doctor.hospitals.through.objects.filter(
            doctor_id=OuterRef('pk'), hospital__status=FacilityStatus.ACTIVE
        )
        active_clinic_m2m = Doctor.clinics.through.objects.filter(
            doctor_id=OuterRef('pk'), clinic__status=FacilityStatus.ACTIVE
        )
        queryset = optimize_doctor_list_queryset(
            Doctor.objects.filter(
                status=FacilityStatus.ACTIVE
            ).filter(
                Q(hospital__isnull=False, hospital__status=FacilityStatus.ACTIVE) |
                Exists(active_hosp_m2m) |
                Q(clinic__isnull=False, clinic__status=FacilityStatus.ACTIVE) |
                Exists(active_clinic_m2m)
            )
        )

        params = self.request.query_params

        # Specialty filter
        specialty = params.get('specialty')
        if specialty and specialty.lower() != 'all':
            queryset = queryset.filter(specialty__iexact=specialty.strip())

        # Location filter
        location = params.get('location')
        if location and location.lower() != 'all':
            queryset = queryset.filter(location__icontains=location.strip())

        # Hospital affiliation filter (safely validated for valid UUID)
        hospital_id = params.get('hospital_id') or params.get('hospital')
        if hospital_id and hospital_id.lower() != 'all':
            try:
                valid_uuid = uuid.UUID(str(hospital_id).strip())
                hosp_match = Doctor.hospitals.through.objects.filter(
                    doctor_id=OuterRef('pk'), hospital_id=valid_uuid
                )
                queryset = queryset.filter(Q(hospital_id=valid_uuid) | Exists(hosp_match))
            except (ValueError, AttributeError):
                return queryset.none()

        # Clinic affiliation filter (safely validated for valid UUID)
        clinic_id = params.get('clinic_id') or params.get('clinic')
        if clinic_id and clinic_id.lower() != 'all':
            try:
                valid_uuid = uuid.UUID(str(clinic_id).strip())
                clinic_match = Doctor.clinics.through.objects.filter(
                    doctor_id=OuterRef('pk'), clinic_id=valid_uuid
                )
                queryset = queryset.filter(Q(clinic_id=valid_uuid) | Exists(clinic_match))
            except (ValueError, AttributeError):
                return queryset.none()

        # Minimum rating filter
        min_rating = params.get('min_rating') or params.get('rating')
        if min_rating:
            try:
                rating_val = float(min_rating)
                queryset = queryset.filter(rating__gte=rating_val)
            except ValueError:
                pass

        # Practicing day filter (e.g. 'Monday', 'Tuesday')
        day = params.get('day') or params.get('practicing_day')
        if day and day.lower() != 'all':
            day_clean = day.capitalize().strip()
            queryset = queryset.filter(schedule__available_days__icontains=day_clean)

        # Search keyword
        search = params.get('search')
        if search:
            q = search.strip()
            hosp_search_m2m = Doctor.hospitals.through.objects.filter(
                doctor_id=OuterRef('pk'), hospital__name__icontains=q
            )
            clinic_search_m2m = Doctor.clinics.through.objects.filter(
                doctor_id=OuterRef('pk'), clinic__name__icontains=q
            )
            queryset = queryset.filter(
                Q(name__icontains=q) |
                Q(name_ar__icontains=q) |
                Q(specialty__icontains=q) |
                Q(location__icontains=q) |
                Q(hospital__name__icontains=q) |
                Exists(hosp_search_m2m) |
                Q(clinic__name__icontains=q) |
                Exists(clinic_search_m2m) |
                Q(about__icontains=q)
            )

        return queryset.order_by('-rating', 'name')

class DoctorDetailView(generics.RetrieveAPIView):
    """Detailed doctor profile with full facility info and practicing schedule."""
    permission_classes = [AllowAny]
    serializer_class = DoctorDetailSerializer

    def get_queryset(self):
        active_hosp_m2m = Doctor.hospitals.through.objects.filter(
            doctor_id=OuterRef('pk'), hospital__status=FacilityStatus.ACTIVE
        )
        active_clinic_m2m = Doctor.clinics.through.objects.filter(
            doctor_id=OuterRef('pk'), clinic__status=FacilityStatus.ACTIVE
        )
        return Doctor.objects.filter(
            status=FacilityStatus.ACTIVE
        ).filter(
            Q(hospital__isnull=False, hospital__status=FacilityStatus.ACTIVE) |
            Exists(active_hosp_m2m) |
            Q(clinic__isnull=False, clinic__status=FacilityStatus.ACTIVE) |
            Exists(active_clinic_m2m)
        ).select_related('hospital', 'clinic', 'schedule').prefetch_related('hospitals', 'clinics')

class DoctorAvailabilityView(views.APIView):
    """
    Dynamic consultation slot availability calculator for a specific date.
    Eliminates race condition collisions by cross-referencing doctor schedule
    against currently booked, non-cancelled appointments.
    Strictly requires both Doctor AND affiliated Hospital/Clinic to be ACTIVE.
    """
    permission_classes = [AllowAny]

    def get(self, request, pk):
        doctor = Doctor.objects.select_related('schedule').filter(
            id=pk,
            status=FacilityStatus.ACTIVE
        ).filter(
            Q(hospital__isnull=False, hospital__status=FacilityStatus.ACTIVE) |
            Q(clinic__isnull=False, clinic__status=FacilityStatus.ACTIVE)
        ).first()

        if not doctor:
            raise NotFound("Doctor not found or not active.")

        date_str = request.query_params.get('date')
        if not date_str:
            raise ValidationError({'date': "Query parameter 'date' (YYYY-MM-DD) is required."})

        try:
            target_date = datetime.strptime(date_str.strip(), '%Y-%m-%d').date()
        except ValueError:
            raise ValidationError({'date': "Invalid date format. Expected YYYY-MM-DD."})

        day_name = target_date.strftime('%A')

        # Check if doctor has an active schedule
        schedule = getattr(doctor, 'schedule', None)
        if not schedule or day_name not in schedule.available_days:
            return Response({
                'doctor_id': str(doctor.id),
                'doctor_name': doctor.name,
                'date': str(target_date),
                'day': day_name,
                'available': False,
                'total_slots': 0,
                'slots': [],
                'booked_slots': []
            }, status=status.HTTP_200_OK)

        # Standard configured slots
        standard_slots = schedule.standard_slots or []

        # Find existing active bookings for this doctor on target date
        booked_slots = list(
            Appointment.objects.filter(
                doctor=doctor,
                date=target_date
            ).exclude(
                status=AppointmentStatus.CANCELLED
            ).values_list('time_slot', flat=True)
        )

        # Available slots = standard configured slots minus booked slots
        available_slots = [slot for slot in standard_slots if slot not in booked_slots]

        return Response({
            'doctor_id': str(doctor.id),
            'doctor_name': doctor.name,
            'date': str(target_date),
            'day': day_name,
            'available': True,
            'total_slots': len(standard_slots),
            'slots': available_slots,
            'booked_slots': booked_slots
        }, status=status.HTTP_200_OK)
