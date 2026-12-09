"""
Platform Admin Photo Management Views.
Handles multi-photo upload to Supabase Storage, categorization, and listing.
"""
from rest_framework import views, status, permissions
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser
from apps.accounts.permissions import IsPlatformAdmin
from apps.importers.storage_service import upload_photo, list_photos, list_all_photos, delete_photo, delete_photos, convert_to_webp
from apps.importers.photo_matcher import match_and_link_doctors, match_and_link_facilities

class AdminPhotoListView(views.APIView):
    """
    List photos in Supabase Storage by category.
    GET /api/v1/admin/photos/?category=doctors|hospitals|logos
    """
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        category = request.query_params.get('category', 'doctors')
        limit = int(request.query_params.get('limit', 100))
        offset = int(request.query_params.get('offset', 0))

        try:
            if offset == 0 and limit >= 1000:
                photos = list_all_photos(category=category)
            else:
                photos = list_photos(category=category, limit=limit, offset=offset)
            return Response({
                'success': True,
                'category': category,
                'count': len(photos),
                'photos': photos
            }, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({
                'success': False,
                'error': str(e)
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class AdminPhotoUploadView(views.APIView):
    """
    Upload one or multiple photos to Supabase Storage.
    POST /api/v1/admin/photos/upload/
    Accepts:
    - category: 'doctors' | 'hospitals' | 'logos'
    - files: array of image files (multipart/form-data)
    """
    permission_classes = [IsPlatformAdmin]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        category = request.data.get('category', 'doctors')
        files = request.FILES.getlist('files')
        if not files:
            # Fallback to single 'file' parameter
            single_file = request.FILES.get('file')
            if single_file:
                files = [single_file]

        if not files:
            return Response({
                'success': False,
                'error': 'No image files provided for upload.'
            }, status=status.HTTP_400_BAD_REQUEST)

        uploaded = []
        errors = []

        for f in files:
            fname = f.name
            try:
                # Basic size guard (25MB max per image)
                if f.size > 25 * 1024 * 1024:
                    errors.append({'name': fname, 'error': 'File exceeds 25 MB limit.'})
                    continue

                content = f.read()
                content_type = f.content_type
                max_dim = 400 if str(category).strip().lower() == 'logos' else 1200
                webp_bytes, webp_mime = convert_to_webp(content, max_dim=max_dim, quality=85)
                if webp_mime == 'image/webp':
                    content = webp_bytes
                    content_type = 'image/webp'
                    base_name = fname.rsplit('.', 1)[0] if '.' in fname else fname
                    fname = f"{base_name}.webp"
                res = upload_photo(
                    file_bytes=content,
                    filename=fname,
                    category=category,
                    content_type=content_type
                )
                uploaded.append(res)
            except Exception as e:
                errors.append({'name': fname, 'error': str(e)})

        matched_doctors_count = 0
        matched_doctors = []
        matched_facilities_count = 0
        matched_facilities = []
        clean_cat = str(category).strip().lower()
        if clean_cat == 'doctors' and uploaded:
            try:
                link_res = match_and_link_doctors(uploaded, overwrite_existing=True)
                matched_doctors_count = link_res.get('matched_count', 0)
                matched_doctors = link_res.get('updated_doctors', [])
            except Exception:
                pass
        elif clean_cat in ('hospitals', 'logos') and uploaded:
            try:
                fac_res = match_and_link_facilities(uploaded, category=clean_cat, overwrite_existing=True)
                matched_facilities_count = fac_res.get('matched_count', 0)
                matched_facilities = fac_res.get('updated_facilities', [])
            except Exception:
                pass

        # Clean up older non-WebP duplicates (.png/.jpg/.jpeg) for newly uploaded .webp photos
        if uploaded:
            try:
                existing_items = list_all_photos(category=clean_cat)
                uploaded_webp_by_stem = {
                    res['name'].rsplit('.', 1)[0].lower(): res['url']
                    for res in uploaded
                    if res.get('name', '').lower().endswith('.webp') and res.get('url')
                }
                dup_items = [
                    item
                    for item in existing_items
                    if not item['name'].lower().endswith('.webp')
                    and '.' in item['name']
                    and item['name'].rsplit('.', 1)[0].lower() in uploaded_webp_by_stem
                ]
                if dup_items:
                    from apps.doctors.models import Doctor
                    from apps.facilities.models import Hospital, Clinic
                    for item in dup_items:
                        new_url = uploaded_webp_by_stem[item['name'].rsplit('.', 1)[0].lower()]
                        old_url = item.get('url')
                        if old_url and new_url and old_url != new_url:
                            Doctor.objects.filter(photo=old_url).update(photo=new_url)
                            Hospital.objects.filter(photo=old_url).update(photo=new_url)
                            Hospital.objects.filter(logo=old_url).update(logo=new_url)
                            Clinic.objects.filter(photo=old_url).update(photo=new_url)
                            Clinic.objects.filter(logo=old_url).update(logo=new_url)
                    delete_photos([item['path'] for item in dup_items])
            except Exception:
                pass

        return Response({
            'success': True,
            'category': category,
            'total': len(files),
            'uploaded_count': len(uploaded),
            'uploaded': uploaded,
            'matched_doctors_count': matched_doctors_count,
            'matched_doctors': matched_doctors,
            'matched_facilities_count': matched_facilities_count,
            'matched_facilities': matched_facilities,
            'errors': errors
        }, status=status.HTTP_201_CREATED if uploaded else status.HTTP_400_BAD_REQUEST)


class AdminPhotoAutoMatchView(views.APIView):
    """
    Match uploaded photos in Supabase Storage ('doctors', 'hospitals', 'logos')
    to matching database records.
    POST /api/v1/admin/photos/auto-match/
    """
    permission_classes = [IsPlatformAdmin]

    def post(self, request):
        category = (request.data.get('category') or 'doctors').strip().lower()
        if category not in ('doctors', 'hospitals', 'logos'):
            return Response(
                {'success': False, 'error': "Category must be 'doctors', 'hospitals', or 'logos'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        overwrite = bool(request.data.get('overwrite', False))
        try:
            photos = list_all_photos(category=category)
            if category == 'doctors':
                link_res = match_and_link_doctors(photos, overwrite_existing=overwrite)
                return Response({
                    'success': True,
                    'category': category,
                    'scanned_photos': len(photos),
                    'matched_count': link_res.get('matched_count', 0),
                    'matched_doctors': link_res.get('updated_doctors', []),
                }, status=status.HTTP_200_OK)
            else:
                fac_res = match_and_link_facilities(photos, category=category, overwrite_existing=overwrite)
                return Response({
                    'success': True,
                    'category': category,
                    'scanned_photos': len(photos),
                    'matched_count': fac_res.get('matched_count', 0),
                    'matched_facilities': fac_res.get('updated_facilities', []),
                }, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({'success': False, 'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class AdminPhotoDeleteView(views.APIView):
    """
    Delete single or multiple photos from Supabase Storage.
    DELETE /api/v1/admin/photos/delete/
    Payload options:
      {"path": "doctors/filename.jpg"}
      {"paths": ["doctors/f1.jpg", "doctors/f2.jpg"]}
    Also supports query params ?path=... or ?paths=... to handle proxies/CDNs that omit DELETE body.
    """
    permission_classes = [IsPlatformAdmin]

    def delete(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        raw_paths = data.get('paths') or request.query_params.getlist('paths')
        single_path = data.get('path') or request.query_params.get('path')

        target_paths = []
        if raw_paths:
            if isinstance(raw_paths, list):
                target_paths.extend([str(p).strip() for p in raw_paths if str(p).strip()])
            elif isinstance(raw_paths, str):
                target_paths.extend([p.strip() for p in raw_paths.split(',') if p.strip()])
        elif single_path:
            target_paths.append(str(single_path).strip())

        if not target_paths:
            return Response({'error': 'Photo path is required.'}, status=status.HTTP_400_BAD_REQUEST)

        success = delete_photos(target_paths)
        if success:
            return Response({
                'success': True,
                'deleted_count': len(target_paths),
                'message': f"{len(target_paths)} photo(s) deleted successfully."
            }, status=status.HTTP_200_OK)
        else:
            return Response({'error': 'Failed to delete photo(s) from storage.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

