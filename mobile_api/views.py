from datetime import timedelta
from decimal import Decimal
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import urllib.parse
import urllib.request
from django.conf import settings
from django.contrib.auth.hashers import make_password, check_password
from django.core.files.storage import FileSystemStorage
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.response import Response

from .models import (
    UserProfile,
    LocationLog,
    StoredMedia,
    FeedPost,
    PostLike,
    PostComment,
    VideoReel,
    ReelLike,
    ReelComment,
    ChatMessage,
    EscrowContract,
    CallSession,
    UserStory,
    UserFollow,
    TeamMember,
    StoryView,
    PaymentTransaction,
    ContentModerationLog,
    Notification,
    LiveStreamSession,
    LiveViewerPeer,
    MarketplaceListing,
    WithdrawalRequest,
    CoinTopUp,
    ServiceBooking,
)
from .serializers import (
    UserProfileSerializer,
    FeedPostSerializer,
    PostCommentSerializer,
    VideoReelSerializer,
    ReelCommentSerializer,
    ChatMessageSerializer,
    EscrowContractSerializer,
)

GOOGLE_CLIENT_ID = os.environ.get(
    'GOOGLE_CLIENT_ID',
    '589519175794-4ue3d2mdr4i2hk84qkljkdosf4ftbdf3.apps.googleusercontent.com',
)


def _extract_client_ip(request):
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    if xff:
        return xff.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', '')


def _lookup_ip_location(ip_address):
    endpoints = []
    if ip_address and not ip_address.startswith(('127.', '10.', '192.168.', '::1')):
        endpoints.append(f'https://ipwho.is/{ip_address}')
        endpoints.append(f'https://ipapi.co/{ip_address}/json/')
    else:
        endpoints.append('https://ipwho.is/')
        endpoints.append('https://ipapi.co/json/')

    for url in endpoints:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'LocalFix-Mobile/1.0'})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                if 'ipwho.is' in url and data.get('success', False):
                    currency = data.get('currency') or {}
                    return {
                        'ip': data.get('ip', ip_address),
                        'city': data.get('city', ''),
                        'region': data.get('region', ''),
                        'country': data.get('country', ''),
                        'country_code': data.get('country_code', 'US'),
                        'currency_code': currency.get('code', 'USD'),
                        'latitude': data.get('latitude'),
                        'longitude': data.get('longitude'),
                    }
                if 'ipapi.co' in url and not data.get('error'):
                    return {
                        'ip': data.get('ip', ip_address),
                        'city': data.get('city', ''),
                        'region': data.get('region', ''),
                        'country': data.get('country_name', ''),
                        'country_code': data.get('country_code', 'US'),
                        'currency_code': data.get('currency', 'USD'),
                        'latitude': data.get('latitude'),
                        'longitude': data.get('longitude'),
                    }
        except Exception:
            continue
    return None


@api_view(['GET'])
def health_check(request):
    return Response({
        'status': 'ok',
        'framework': 'Django REST Framework',
        'service': 'localfix-app-backend',
        'timestamp': timezone.now().isoformat(),
    })


@api_view(['GET'])
def location_from_ip(request):
    ip_address = _extract_client_ip(request)
    loc = _lookup_ip_location(ip_address)
    if not loc:
        return Response(
            {'success': False, 'error': 'Unable to resolve IP location right now.'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return Response({'success': True, 'location': loc})


@api_view(['POST'])
def auth_register(request):
    return Response(
        {
            'success': False,
            'google_only': True,
            'error': 'Sign up is Google-only on LocalFix. Please tap Continue with Google.',
        },
        status=status.HTTP_403_FORBIDDEN,
    )


@api_view(['POST'])
def auth_login(request):
    return Response(
        {
            'success': False,
            'google_only': True,
            'error': 'Login is Google-only on LocalFix. Please tap Continue with Google.',
        },
        status=status.HTTP_403_FORBIDDEN,
    )


@api_view(['POST'])
def auth_google(request):
    id_token = (request.data.get('id_token') or '').strip()
    role = (request.data.get('role') or 'Customer').strip()
    profession = (request.data.get('profession') or request.data.get('trade') or '').strip()
    city = (request.data.get('city') or '').strip()
    country_code = (request.data.get('country_code') or 'US').strip().upper()

    if not id_token:
        return Response({'success': False, 'error': 'Missing Google id_token.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        verify_url = f'https://oauth2.googleapis.com/tokeninfo?id_token={id_token}'
        with urllib.request.urlopen(verify_url, timeout=8) as resp:
            info = json.loads(resp.read().decode('utf-8'))
    except Exception:
        return Response({'success': False, 'error': 'Invalid or expired Google token.'}, status=status.HTTP_401_UNAUTHORIZED)

    aud = info.get('aud', '')
    if aud != GOOGLE_CLIENT_ID:
        return Response(
            {'success': False, 'error': 'Google token audience does not match LocalFix Client ID.'},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    email = (info.get('email') or '').strip().lower()
    if not email:
        return Response({'success': False, 'error': 'Google account has no email.'}, status=status.HTTP_400_BAD_REQUEST)

    # Validate profession if provided (reject bad / illegal / NSFW professions like assassin, porn star, sex escort)
    if profession:
        prof_ok, prof_err, is_bad_prof = _validate_profession_input(profession)
        if not prof_ok:
            existing_prof = UserProfile.objects.filter(email__iexact=email).first()
            if is_bad_prof and existing_prof:
                return _apply_moderation_strike(
                    existing_prof,
                    content_type='profession',
                    caption=profession,
                    reason=prof_err,
                )
            return Response(
                {
                    'success': False,
                    'moderation_action': 'warning' if is_bad_prof else 'invalid_profession',
                    'error': prof_err,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    name = info.get('name') or email.split('@')[0]
    google_sub = info.get('sub') or ''
    picture = info.get('picture') or ''
    handle = '@' + email.split('@')[0].replace('.', '_')

    profile, created = UserProfile.objects.get_or_create(
        email=email,
        defaults={
            'name': name,
            'handle': handle,
            'google_id': google_sub,
            'auth_provider': 'google',
            'avatar_url': picture,
            'role': role if role in ('Customer', 'Artisan') else 'Customer',
            'trade': profession or 'Verified Member',
            'city': city,
            'country_code': country_code,
            'is_company_verified': email.endswith('@localfix.com'),
        },
    )
    if not created:
        changed = []
        if role in ('Customer', 'Artisan') and profile.role != role:
            profile.role = role
            changed.append('role')
        if profession and profile.trade != profession:
            profile.trade = profession
            changed.append('trade')
        if not profile.google_id and google_sub:
            profile.google_id = google_sub
            changed.append('google_id')
        if not profile.avatar_url and picture:
            profile.avatar_url = picture
            changed.append('avatar_url')
        if changed:
            profile.save(update_fields=changed)

    token = f'lf_g_{secrets.token_urlsafe(32)}'
    return Response({'success': True, 'token': token, 'user': UserProfileSerializer(profile).data})


# ---- REAL PAYMENT VERIFICATION (PAYSTACK / STRIPE — NO FREE BADGES) ----

PLAN_PRICING = {
    'weekly': {'days': 7, 'usd_cents': 299, 'ngn_kobo': 450000, 'label': 'Weekly Verified (7 Days)'},
    'monthly': {'days': 30, 'usd_cents': 899, 'ngn_kobo': 1350000, 'label': 'Monthly Verified (30 Days)'},
    'yearly': {'days': 365, 'usd_cents': 7999, 'ngn_kobo': 12000000, 'label': 'Yearly Verified (365 Days)'},
}


@api_view(['POST'])
def subscription_checkout_view(request):
    """Creates a REAL Paystack or Stripe checkout link for Weekly / Monthly / Yearly Verification Badge."""
    email = (request.data.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    plan = (request.data.get('plan') or '').strip().lower()
    currency = (request.data.get('currency') or 'USD').strip().upper()
    if not email or plan not in PLAN_PRICING:
        return Response(
            {'success': False, 'error': 'Valid email and plan (weekly, monthly, yearly) are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    profile = UserProfile.objects.filter(email__iexact=email).first()
    if not profile:
        return Response({'success': False, 'error': 'User account not found.'}, status=status.HTTP_404_NOT_FOUND)

    pricing = PLAN_PRICING[plan]
    paystack_key = os.environ.get('PAYSTACK_SECRET_KEY', '').strip()
    stripe_key = os.environ.get('STRIPE_SECRET_KEY', '').strip()

    # 1. Real Paystack Checkout
    if paystack_key:
        ref = f'lf_ps_{plan}_{secrets.token_hex(8)}'
        amount_kobo = pricing['ngn_kobo'] if currency == 'NGN' else pricing['usd_cents']
        use_curr = 'NGN' if currency == 'NGN' else 'USD'
        payload = json.dumps({
            'email': email,
            'amount': amount_kobo,
            'currency': use_curr,
            'reference': ref,
            'metadata': {'plan': plan, 'email': email, 'app': 'LocalFix'},
        }).encode('utf-8')
        try:
            req = urllib.request.Request(
                'https://api.paystack.co/transaction/initialize',
                data=payload,
                headers={
                    'Authorization': f'Bearer {paystack_key}',
                    'Content-Type': 'application/json',
                },
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            if data.get('status') is True and data.get('data', {}).get('authorization_url'):
                PaymentTransaction.objects.create(
                    user_email=email,
                    plan=plan,
                    provider='paystack',
                    reference=ref,
                    amount_minor=amount_kobo,
                    currency=use_curr,
                    status='pending',
                )
                return Response({
                    'success': True,
                    'provider': 'paystack',
                    'reference': ref,
                    'checkout_url': data['data']['authorization_url'],
                })
        except Exception as exc:
            return Response(
                {'success': False, 'error': f'Paystack initialization failed: {exc}'},
                status=status.HTTP_502_BAD_GATEWAY,
            )

    # 2. Real Stripe Checkout
    if stripe_key:
        ref = f'lf_st_{plan}_{secrets.token_hex(8)}'
        form_data = urllib.parse.urlencode({
            'mode': 'payment',
            'customer_email': email,
            'success_url': 'https://localfix-app-backend.onrender.com/?payment=success',
            'cancel_url': 'https://localfix-app-backend.onrender.com/?payment=cancelled',
            'line_items[0][price_data][currency]': 'usd',
            'line_items[0][price_data][unit_amount]': str(pricing['usd_cents']),
            'line_items[0][price_data][product_data][name]': f"LocalFix {pricing['label']}",
            'line_items[0][quantity]': '1',
            'client_reference_id': ref,
        }).encode('utf-8')
        auth_b64 = base64.b64encode(f'{stripe_key}:'.encode('utf-8')).decode('ascii')
        try:
            req = urllib.request.Request(
                'https://api.stripe.com/v1/checkout/sessions',
                data=form_data,
                headers={
                    'Authorization': f'Basic {auth_b64}',
                    'Content-Type': 'application/x-www-form-urlencoded',
                },
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            session_id = data.get('id')
            checkout_url = data.get('url')
            if session_id and checkout_url:
                PaymentTransaction.objects.create(
                    user_email=email,
                    plan=plan,
                    provider='stripe',
                    reference=session_id,
                    amount_minor=pricing['usd_cents'],
                    currency='USD',
                    status='pending',
                )
                return Response({
                    'success': True,
                    'provider': 'stripe',
                    'reference': session_id,
                    'checkout_url': checkout_url,
                })
        except Exception as exc:
            return Response(
                {'success': False, 'error': f'Stripe checkout failed: {exc}'},
                status=status.HTTP_502_BAD_GATEWAY,
            )

    # Strict: NEVER grant a verification badge without real payment gateway!
    return Response(
        {
            'success': False,
            'payment_gateway_required': True,
            'error': 'Real payment is required for Verification Badges. Set PAYSTACK_SECRET_KEY or STRIPE_SECRET_KEY in Render Environment Variables to accept live payments.',
        },
        status=status.HTTP_402_PAYMENT_REQUIRED,
    )


@api_view(['POST'])
def verify_subscription_view(request):
    """Strictly verifies real Paystack / Stripe payment BEFORE activating Weekly/Monthly/Yearly badge."""
    email = (request.data.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    plan = (request.data.get('plan') or '').strip().lower()
    reference = (request.data.get('reference') or request.data.get('payment_reference') or '').strip()
    provider = (request.data.get('provider') or 'paystack').strip().lower()

    if not email or plan not in PLAN_PRICING or not reference:
        return Response(
            {'success': False, 'error': 'Real payment reference, email, and valid plan are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    profile = UserProfile.objects.filter(email__iexact=email).first()
    if not profile:
        return Response({'success': False, 'error': 'User profile not found.'}, status=status.HTTP_404_NOT_FOUND)

    tx = PaymentTransaction.objects.filter(reference=reference, user_email__iexact=email).first()
    if tx and tx.status == 'paid':
        return Response({
            'success': True,
            'plan': tx.plan,
            'verified_until': profile.verified_until.isoformat() if profile.verified_until else '',
            'user': UserProfileSerializer(profile).data,
        })

    paid_confirmed = False
    paystack_key = os.environ.get('PAYSTACK_SECRET_KEY', '').strip()
    stripe_key = os.environ.get('STRIPE_SECRET_KEY', '').strip()

    if provider == 'paystack' and paystack_key:
        try:
            req = urllib.request.Request(
                f'https://api.paystack.co/transaction/verify/{urllib.parse.quote(reference)}',
                headers={'Authorization': f'Bearer {paystack_key}', 'Accept': 'application/json', 'User-Agent': 'LocalFix-Backend/1.0 (https://localfix.app)'},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            tx_data = data.get('data') or {}
            if data.get('status') is True and tx_data.get('status') == 'success':
                paid_confirmed = True
        except Exception:
            paid_confirmed = False
    elif provider == 'stripe' and stripe_key:
        try:
            auth_b64 = base64.b64encode(f'{stripe_key}:'.encode('utf-8')).decode('ascii')
            req = urllib.request.Request(
                f'https://api.stripe.com/v1/checkout/sessions/{urllib.parse.quote(reference)}',
                headers={'Authorization': f'Basic {auth_b64}'},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            if data.get('payment_status') == 'paid':
                paid_confirmed = True
        except Exception:
            paid_confirmed = False

    if not paid_confirmed:
        return Response(
            {
                'success': False,
                'error': 'Payment not confirmed yet. Complete checkout first, then tap Verify Payment.',
            },
            status=status.HTTP_402_PAYMENT_REQUIRED,
        )

    now = timezone.now()
    days = PLAN_PRICING[plan]['days']
    base_time = profile.verified_until if (profile.verified_until and profile.verified_until > now) else now
    profile.verified_plan = plan
    profile.verified_until = base_time + timedelta(days=days)
    profile.save(update_fields=['verified_plan', 'verified_until', 'updated_at'])

    if tx:
        tx.status = 'paid'
        tx.verified_at = now
        tx.save(update_fields=['status', 'verified_at'])

    return Response({
        'success': True,
        'plan': plan,
        'verified_until': profile.verified_until.isoformat(),
        'user': UserProfileSerializer(profile).data,
    })


@api_view(['GET'])
def users_list_view(request):
    exclude_email = (request.query_params.get('excludeEmail') or '').strip().lower()
    viewer_email = (request.query_params.get('viewerEmail') or exclude_email or '').strip().lower()
    qs = UserProfile.objects.all().order_by('-created_at')
    if exclude_email:
        qs = qs.exclude(email__iexact=exclude_email)

    following_set = set()
    followers_of_viewer_set = set()
    team_set = set()
    if viewer_email:
        following_set = set(
            e.lower() for e in UserFollow.objects.filter(follower_email__iexact=viewer_email).values_list('following_email', flat=True)
        )
        followers_of_viewer_set = set(
            e.lower() for e in UserFollow.objects.filter(following_email__iexact=viewer_email).values_list('follower_email', flat=True)
        )
        team_set = set(
            e.lower() for e in TeamMember.objects.filter(employer_email__iexact=viewer_email).values_list('employee_email', flat=True)
        )

    follower_counts = {}
    for fe in UserFollow.objects.values_list('following_email', flat=True):
        key = (fe or '').lower()
        follower_counts[key] = follower_counts.get(key, 0) + 1

    data = []
    for u in qs:
        item = UserProfileSerializer(u).data
        em = u.email.lower()
        # Privacy protection: NEVER expose exact street address in public user listings
        item['exact_address'] = ''
        if item.get('latitude') is not None and item.get('longitude') is not None:
            # Round to ~1km general area precision so exact home address is never exposed
            item['latitude'] = round(float(item['latitude']), 2)
            item['longitude'] = round(float(item['longitude']), 2)
        item['gps_accuracy'] = None
        item['is_following'] = em in following_set
        item['follows_me'] = em in followers_of_viewer_set
        item['in_my_team'] = em in team_set
        item['followers_count'] = follower_counts.get(em, 0)
        data.append(item)
    return Response({'success': True, 'users': data})


@api_view(['GET', 'PUT', 'PATCH'])
def profile_view(request):
    email = (
        request.query_params.get('email')
        or request.headers.get('X-User-Email')
        or request.data.get('email')
        or ''
    ).strip().lower()

    profile = UserProfile.objects.filter(email=email).first() if email else UserProfile.objects.first()
    if not profile:
        return Response({'success': False, 'error': 'Profile not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response({'success': True, 'profile': UserProfileSerializer(profile).data})

    # Prevent manual location spoofing via /api/profile/ (location is auto-locked via device GPS /api/location/update/)
    payload = dict(request.data)
    for locked_field in ('city', 'exact_address', 'latitude', 'longitude', 'gps_accuracy', 'location_updated_at'):
        payload.pop(locked_field, None)

    # Support either "profession" or "trade" and validate for EVERY user (Customer or Artisan)
    incoming_prof = (payload.get('profession') or payload.get('trade') or '').strip()
    if 'profession' in payload:
        payload.pop('profession', None)
        if incoming_prof:
            payload['trade'] = incoming_prof
    if incoming_prof:
        prof_ok, prof_err, is_bad_prof = _validate_profession_input(incoming_prof)
        if not prof_ok:
            if is_bad_prof:
                return _apply_moderation_strike(
                    profile,
                    content_type='profession',
                    caption=incoming_prof,
                    reason=prof_err,
                )
            return Response({'success': False, 'error': prof_err}, status=status.HTTP_400_BAD_REQUEST)

    serializer = UserProfileSerializer(profile, data=payload, partial=True)
    if serializer.is_valid():
        serializer.save()
        return Response({'success': True, 'profile': serializer.data})
    return Response({'success': False, 'errors': serializer.errors}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
def update_gps_location_view(request):
    """Stores exact real-time GPS coordinates & reverse-geocoded street address from the user's device."""
    email = (request.data.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    if not email:
        return Response({'success': False, 'error': 'User email is required.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        lat = float(request.data.get('latitude'))
        lng = float(request.data.get('longitude'))
    except (TypeError, ValueError):
        return Response({'success': False, 'error': 'Valid latitude and longitude are required.'}, status=status.HTTP_400_BAD_REQUEST)

    exact_address = (request.data.get('exact_address') or '').strip()
    city = (request.data.get('city') or '').strip()
    country_code = (request.data.get('country_code') or '').strip().upper()
    accuracy = None
    if request.data.get('accuracy') is not None:
        try:
            accuracy = float(request.data.get('accuracy'))
        except (TypeError, ValueError):
            accuracy = None

    profile = UserProfile.objects.filter(email__iexact=email).first()
    if not profile:
        return Response({'success': False, 'error': 'User profile not found.'}, status=status.HTTP_404_NOT_FOUND)

    profile.latitude = lat
    profile.longitude = lng
    if exact_address:
        profile.exact_address = exact_address
    if city:
        profile.city = city
    if country_code:
        profile.country_code = country_code[:8]
    if accuracy is not None:
        profile.gps_accuracy = accuracy
    profile.location_updated_at = timezone.now()
    profile.save()

    LocationLog.objects.create(
        user=profile,
        email=profile.email,
        latitude=lat,
        longitude=lng,
        exact_address=exact_address or profile.exact_address,
        city=city or profile.city,
        country_code=country_code or profile.country_code,
        accuracy=accuracy,
    )

    return Response({'success': True, 'user': UserProfileSerializer(profile).data})


@api_view(['GET'])
def location_history_view(request):
    """Returns area-only GPS check-in history (exact street address is hidden for user privacy)."""
    email = (request.query_params.get('email') or '').strip().lower()
    qs = LocationLog.objects.all()
    if email:
        qs = qs.filter(email__iexact=email)
    logs = [
        {
            'id': log.id,
            'email': log.email,
            'latitude': round(float(log.latitude), 2) if log.latitude is not None else None,
            'longitude': round(float(log.longitude), 2) if log.longitude is not None else None,
            'area': log.city or 'Global',
            'city': log.city,
            'country_code': log.country_code,
            'recorded_at': log.recorded_at.isoformat(),
        }
        for log in qs[:50]
    ]
    return Response({'success': True, 'count': len(logs), 'history': logs})


def _upload_to_cloudinary(raw_bytes: bytes, uuid_key: str, safe_name: str, content_type: str):
    """Upload media bytes to Cloudinary when configured; returns secure HTTPS URL or None."""
    cloudinary_url = (os.environ.get('CLOUDINARY_URL') or '').strip()
    cloud_name = (os.environ.get('CLOUDINARY_CLOUD_NAME') or '').strip()
    api_key = (os.environ.get('CLOUDINARY_API_KEY') or '').strip()
    api_secret = (os.environ.get('CLOUDINARY_API_SECRET') or '').strip()

    if not cloudinary_url and not (cloud_name and api_key and api_secret):
        return None

    try:
        import io
        import cloudinary
        import cloudinary.uploader

        if cloudinary_url:
            cloudinary.config(cloudinary_url=cloudinary_url, secure=True)
        else:
            cloudinary.config(
                cloud_name=cloud_name,
                api_key=api_key,
                api_secret=api_secret,
                secure=True,
            )

        folder = (os.environ.get('CLOUDINARY_FOLDER') or 'localfix').strip() or 'localfix'
        file_obj = io.BytesIO(raw_bytes)
        file_obj.name = safe_name
        is_video = content_type.startswith('video/') or safe_name.lower().endswith(
            ('.mp4', '.mov', '.webm', '.mkv', '.avi', '.m4v')
        )
        resource_type = 'video' if is_video else 'auto'

        if len(raw_bytes) > 15 * 1024 * 1024:
            result = cloudinary.uploader.upload_large(
                file_obj,
                resource_type=resource_type,
                folder=folder,
                public_id=uuid_key,
                overwrite=True,
                unique_filename=False,
            )
        else:
            result = cloudinary.uploader.upload(
                file_obj,
                resource_type=resource_type,
                folder=folder,
                public_id=uuid_key,
                overwrite=True,
                unique_filename=False,
            )
        return result.get('secure_url') or result.get('url')
    except Exception as exc:
        print(f'[LocalFix] Cloudinary upload error (falling back to DB): {exc}')
        return None


@api_view(['POST'])
@parser_classes([MultiPartParser, FormParser])
def media_upload_view(request):
    uploaded = request.FILES.get('file')
    if not uploaded:
        return Response({'success': False, 'error': 'No file provided.'}, status=status.HTTP_400_BAD_REQUEST)

    raw_bytes = uploaded.read()
    ext = os.path.splitext(uploaded.name)[1].lower() or '.bin'
    uuid_key = f'lf_{secrets.token_hex(10)}'
    safe_name = f'{uuid_key}{ext}'
    content_type = uploaded.content_type or mimetypes.guess_type(safe_name)[0] or 'application/octet-stream'

    # Prefer Cloudinary CDN (25 GB free tier) so videos/images never fill up PostgreSQL quota!
    cloud_url = _upload_to_cloudinary(raw_bytes, uuid_key, safe_name, content_type)
    if cloud_url:
        return Response(
            {'success': True, 'url': cloud_url, 'filename': safe_name, 'storage': 'cloudinary'},
            status=status.HTTP_201_CREATED,
        )

    # Fallback: store in database if Cloudinary env vars are not configured yet
    StoredMedia.objects.create(
        uuid_key=uuid_key,
        filename=safe_name,
        content_type=content_type,
        data=raw_bytes,
        size=len(raw_bytes),
    )

    rel_url = f'{settings.MEDIA_URL}db/{uuid_key}/{safe_name}'
    abs_url = request.build_absolute_uri(rel_url)
    if 'onrender.com' in abs_url and abs_url.startswith('http://'):
        abs_url = abs_url.replace('http://', 'https://', 1)
    return Response(
        {'success': True, 'url': abs_url, 'filename': safe_name, 'storage': 'database'},
        status=status.HTTP_201_CREATED,
    )


# ---- STRICT CONTENT, PROFESSION & NSFW MODERATION (3 WARNINGS -> 7-DAY BLOCK -> 1 MONTH+ BLOCK) ----

BAD_PROFESSION_AND_NSFW_TERMS = {
    # Violent / Illegal professions & crimes
    'assassin', 'assasin', 'assassins', 'hitman', 'hit man', 'contract killer', 'killer',
    'murder', 'murderer', 'mercenary', 'terrorist', 'bomber', 'bomb', 'kidnap', 'kidnapper',
    'thief', 'robber', 'robbery', 'burglar', 'steal', 'stealing', 'gangster', 'cultist',
    'arms dealer', 'gun dealer', 'weapon dealer', 'smuggler', 'trafficker', 'human trafficking',
    'extortion', 'blackmail', 'arson', 'arsonist',
    # Drugs
    'drug dealer', 'weed dealer', 'crack dealer', 'cocaine', 'heroin', 'meth', 'methamphetamine',
    'narcotics', 'cartel', 'trafficking',
    # Adult / Sex / Escort / Porn professions
    'porn', 'porn star', 'pornstar', 'porno', 'pornography', 'sex escort', 'sex excort',
    'escort', 'excort', 'sex worker', 'sexworker', 'prostitute', 'prostitution', 'hooker',
    'stripper', 'camgirl', 'camboy', 'onlyfans', 'only fans', 'call girl', 'call boy',
    'pimp', 'brothel', 'sugar daddy', 'sugar mummy', 'gigolo', 'adult actor', 'adult actress',
    'adult entertainer', 'adult model', 'erotic', 'dominatrix', 'nude model', 'naked model',
    'sex tape', 'sextape', 'sex video', 'pornhub', 'xvideos', 'xnxx', 'brazzers', 'chaturbate',
    # Nude / Naked / Explicit NSFW terms
    'nude', 'nudes', 'naked', 'nudity', 'topless', 'bottomless', 'nsfw', 'xxx', 'explicit',
    'send nudes', 'nude pic', 'naked pic', 'nude photo', 'naked photo', 'nude video', 'naked video',
    'boobs', 'tits', 'nipple', 'nipples', 'penis', 'vagina', 'dick', 'pussy', 'cock',
    'blowjob', 'handjob', 'orgy', 'threesome', 'masturbate', 'hentai', 'hookup', 'hook up',
    # Scams & Fraud
    'scam', 'scammer', 'fraud', 'fraudster', 'yahoo boy', 'yahooboy', '419', 'ponzi',
    'carding', 'phishing', 'money laundering', 'launderer', 'hacker', 'hacking',
    'counterfeit', 'forger', 'forgery', 'pyramid scheme', 'bitcoin doubler', 'investment doubler',
    # Profanity / severe abuse
    'fuck', 'fucking', 'fucker', 'motherfucker', 'bitch', 'whore', 'slut', 'cunt',
}

INVALID_PROFESSION_PLACEHOLDERS = {
    'none', 'nothing', 'n/a', 'na', 'nil', 'null', 'undefined', 'test', 'testing',
    'asdf', 'qwerty', 'abc', 'abcd', 'xyz', '123', '1234', '12345', 'idk',
    'stuff', 'things', 'anything', 'everything', 'hello', 'hi', 'hey', 'lol', 'lmao',
}

NON_FIX_BLOCKED_TERMS = {
    'dance', 'dancing', 'twerk', 'twerking', 'party', 'clubbing', 'selfie', 'meme', 'memes',
    'comedy', 'prank', 'skit', 'music video', 'song', 'rap', 'betting', 'gambling', 'casino',
    'bitcoin', 'crypto', 'forex', 'giveaway', 'dating', 'sexy', 'bikini', 'ootd',
    'mukbang', 'football match', 'soccer highlights', 'movie trailer', 'netflix', 'gaming',
    'fortnite', 'pubg', 'tiktok trend', 'dance challenge', 'politics', 'election', 'gossip',
    'celebrity drama', 'follow for follow', 'f4f', 'sub4sub', 'single and searching',
    'looking for love', 'fixed match', 'sure odds', 'free money', 'airdrop', 'shitpost',
}

FIX_RELEVANT_TERMS = {
    'fix', 'fixed', 'fixing', 'repair', 'repaired', 'repairing', 'install', 'installed',
    'installation', 'maintenance', 'maintain', 'service', 'servicing', 'troubleshoot', 'diagnose',
    'diagnostic', 'replace', 'replacement', 'upgrade', 'mount', 'mounted', 'wire', 'wiring',
    'electrical', 'electrician', 'solar', 'inverter', 'battery', 'panel', 'breaker', 'socket',
    'switch', 'voltage', 'light', 'lighting', 'plumbing', 'plumber', 'pipe', 'leak', 'leaking',
    'tap', 'faucet', 'sink', 'toilet', 'drain', 'pump', 'heater', 'boiler', 'water', 'ac',
    'aircon', 'air conditioner', 'hvac', 'cooling', 'compressor', 'fridge', 'freezer',
    'generator', 'gen', 'mechanic', 'auto', 'car', 'engine', 'brake', 'brakes', 'tire', 'tyre',
    'oil change', 'transmission', 'carpenter', 'carpentry', 'wood', 'door', 'cabinet', 'furniture',
    'roof', 'roofing', 'ceiling', 'tile', 'tiling', 'paint', 'painting', 'plaster', 'wall',
    'weld', 'welder', 'welding', 'gate', 'fence', 'lock', 'locksmith', 'window', 'glass', 'phone repair',
    'screen', 'laptop', 'computer', 'tv', 'television', 'appliance', 'washer', 'washing machine',
    'microwave', 'oven', 'cctv', 'camera install', 'smart home', 'router', 'wifi', 'network',
    'renovation', 'remodel', 'construction', 'masonry', 'concrete', 'tool', 'tools', 'artisan',
    'technician', 'handyman', 'work', 'job', 'project', 'quote', 'inspection', 'before and after',
    'broken', 'fault', 'faulty', 'damaged', 'crack', 'cracked', 'clogged', 'blocked', 'cleaning',
    'build', 'building', 'built', 'restore', 'restoration', 'fabricate', 'tailor', 'sewing',
    'cobbler', 'shoe', 'upholstery', 'borehole', 'fumigation', 'pest', 'garden', 'landscaping',
    'barber', 'salon', 'laundry', 'watchmaker', 'elevator', 'lift', 'drone', 'printer',
}


def _match_terms(text, terms):
    lower = (text or '').lower()
    if not lower:
        return None
    for term in terms:
        pattern = r'(?<![a-z0-9])' + re.escape(term) + r'(?![a-z0-9])'
        if re.search(pattern, lower):
            return term
    return None


def _validate_profession_input(profession):
    """
    Validates any custom user-entered profession (supports good professions we don't know!).
    Returns (is_valid, error_message, is_bad_or_prohibited).
    """
    cleaned = (profession or '').strip()
    if len(cleaned) < 2:
        return False, 'Please enter your profession before continuing (e.g. Plumber, Solar Tech, Tailor, Watchmaker).', False
    if len(cleaned) > 100:
        return False, 'Profession name is too long (maximum 100 characters).', False
    letters = re.findall(r'[a-zA-Z]', cleaned)
    if len(letters) < 2:
        return False, 'Please enter a real profession name using letters.', False
    if re.search(r'(.)\1{3,}', cleaned.lower()):
        return False, 'Please enter a real profession instead of repeated characters.', False
    if cleaned.lower() in INVALID_PROFESSION_PLACEHOLDERS:
        return False, f'"{cleaned}" is not a valid profession. Please enter your real profession or craft.', False

    bad_match = _match_terms(cleaned, BAD_PROFESSION_AND_NSFW_TERMS)
    if bad_match:
        return (
            False,
            f'Prohibited profession detected ("{cleaned}"). Illegal, violent, adult, or harmful professions '
            f'(such as assassin, porn star, or sex escort) are strictly banned on LocalFix.',
            True,
        )
    return True, '', False


def _is_content_safe_for_public_feed(text='', profession='', media_urls=None):
    """
    Safety filter for Home & Watch pages so bad posts, non-fix posts, bad professions,
    and nude/naked posts NEVER appear on the Watch or Home page.
    """
    media_str = ' '.join([str(u or '') for u in (media_urls or [])])
    combined_all = f'{text or ""} {profession or ""} {media_str}'.strip()

    if _match_terms(combined_all, BAD_PROFESSION_AND_NSFW_TERMS):
        return False
    if profession and profession.strip().lower() not in ('verified member', 'verified pro', 'member', 'customer', 'artisan'):
        prof_ok, _, is_bad = _validate_profession_input(profession)
        if is_bad:
            return False
    if _match_terms(text, NON_FIX_BLOCKED_TERMS):
        return False
    return True


def _apply_moderation_strike(profile, content_type, caption, reason):
    """
    Escalating moderation policy:
    - 1st, 2nd, 3rd violation: Warning (content rejected, NOT published).
    - 4th violation: Account blocked for 7 days.
    - 5th+ violation: Account blocked for 1 month (30 days) and above (30, 60, 90, 120... days).
    """
    now = timezone.now()
    if not profile:
        return Response(
            {
                'success': False,
                'moderation_action': 'warning',
                'warning_count': 1,
                'warnings_remaining': 2,
                'error': f'WARNING (1 of 3): {reason} Your content was NOT published to Home or Watch.',
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    profile.warning_count += 1
    strikes = profile.warning_count

    if strikes <= 3:
        action = f'warning_{strikes}'
        profile.save(update_fields=['warning_count', 'updated_at'])
        ContentModerationLog.objects.create(
            user_email=profile.email,
            content_type=content_type,
            caption=(caption or '')[:300],
            reason=reason,
            action_taken='warning',
        )
        remaining = 3 - strikes
        next_consequence = (
            'Next violation (4th strike) will block your account for 7 days, and continuing will block it for 1 month and above.'
            if remaining == 0
            else f'You have {remaining} warning(s) left before a 7-day account block (and 1 month+ block if it continues).'
        )
        msg = (
            f'WARNING ({strikes} of 3): {reason} '
            f'Your post was blocked and will NOT appear on Home or Watch. {next_consequence}'
        )
        try:
            _push_notification(
                recipient_email=profile.email,
                actor_email='moderation@localfix.com',
                actor_name='LocalFix Safety',
                notif_type='moderation',
                title=f'Policy Warning {strikes} of 3',
                body=msg,
            )
        except Exception:
            pass
        return Response(
            {
                'success': False,
                'moderation_action': 'warning',
                'warning_count': strikes,
                'warnings_remaining': remaining,
                'error': msg,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if strikes == 4:
        lock_days = 7
        action = 'locked_7_days'
        profile.lock_reason = f'4th policy violation (7-day account block): {reason[:160]}'
        lock_label = '7 DAYS'
    else:
        # 5th offense = 30 days (1 month), 6th = 60 days (2 months), 7th = 90 days (3 months), etc.
        months = strikes - 4
        lock_days = 30 * months
        action = 'locked_30_plus_days'
        profile.lock_reason = f'Strike #{strikes} repeated violation ({lock_days}-day / {months}-month+ block): {reason[:140]}'
        lock_label = f'{lock_days} DAYS ({months} MONTH{"S" if months > 1 else ""})'

    profile.locked_until = now + timedelta(days=lock_days)
    profile.save(update_fields=['warning_count', 'locked_until', 'lock_reason', 'updated_at'])
    ContentModerationLog.objects.create(
        user_email=profile.email,
        content_type=content_type,
        caption=(caption or '')[:300],
        reason=reason,
        action_taken=action,
    )
    unlock_str = profile.locked_until.strftime('%Y-%m-%d %H:%M UTC')
    msg = (
        f'ACCOUNT BLOCKED FOR {lock_label} (Strike #{strikes}): {reason} '
        f'Your content was NOT shown on Home or Watch and your account is blocked until {unlock_str}.'
    )
    try:
        _push_notification(
            recipient_email=profile.email,
            actor_email='moderation@localfix.com',
            actor_name='LocalFix Safety',
            notif_type='moderation',
            title=f'Account Blocked for {lock_label}',
            body=msg,
        )
    except Exception:
        pass
    return Response(
        {
            'success': False,
            'moderation_action': action,
            'warning_count': strikes,
            'lock_days': lock_days,
            'locked_until': profile.locked_until.isoformat(),
            'error': msg,
        },
        status=status.HTTP_403_FORBIDDEN,
    )


def _moderate_fixes_only_content(user_email, text, content_type, category='', profession='', media_urls=None):
    """
    Enforces LocalFix Safety & Fixes-Only Policy:
    - If account is already blocked -> 403 block.
    - Rejects bad professions (assassin, porn star, sex escort, etc.), nude/naked/NSFW content,
      bad posts, and non-fix posts.
    - 1st, 2nd, 3rd offense: Warning (content NOT published to Home or Watch).
    - 4th offense: Account BLOCKED for 7 DAYS.
    - 5th+ offense: Account BLOCKED for 1 MONTH (30 days) and above.
    Returns None if allowed, or a DRF Response if blocked.
    """
    now = timezone.now()
    profile = UserProfile.objects.filter(email__iexact=user_email).first() if user_email else None

    if profile and profile.locked_until and profile.locked_until > now:
        unlock_str = profile.locked_until.strftime('%Y-%m-%d %H:%M UTC')
        days_left = max(1, (profile.locked_until - now).days + (1 if (profile.locked_until - now).seconds > 0 else 0))
        return Response(
            {
                'success': False,
                'moderation_action': 'already_locked',
                'locked_until': profile.locked_until.isoformat(),
                'days_remaining': days_left,
                'warning_count': profile.warning_count,
                'error': f'Your account is blocked for {days_left} more day(s) until {unlock_str}. Reason: {profile.lock_reason}',
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    clean_prof = (profession or '').strip()
    media_str = ' '.join([str(u or '') for u in (media_urls or [])])
    combined_all = f'{text or ""} {category or ""} {clean_prof} {media_str}'.strip()

    # 1. Check bad / illegal / violent / adult / nude / naked terms first (ALWAYS a violation!)
    bad_match = _match_terms(combined_all, BAD_PROFESSION_AND_NSFW_TERMS)
    if bad_match:
        return _apply_moderation_strike(
            profile,
            content_type=content_type,
            caption=f'{clean_prof} | {text}',
            reason='Bad, nude/naked, explicit, or prohibited profession/content detected. This is strictly not allowed on LocalFix.',
        )

    # 2. Validate custom profession if supplied
    if clean_prof:
        prof_ok, prof_err, is_bad_prof = _validate_profession_input(clean_prof)
        if not prof_ok:
            if is_bad_prof:
                return _apply_moderation_strike(
                    profile,
                    content_type=content_type,
                    caption=clean_prof,
                    reason=prof_err,
                )
            return Response(
                {'success': False, 'moderation_action': 'invalid_profession', 'error': prof_err},
                status=status.HTTP_400_BAD_REQUEST,
            )

    # 3. Check clearly off-topic / non-fix indicators (strictly check real caption text, NOT category!)
    combined_text = f'{text or ""}'.lower().strip()
    if len(combined_text) < 5:
        return _apply_moderation_strike(
            profile,
            content_type=content_type,
            caption=text,
            reason='Please describe the real fix, repair, or service in your post. Empty or non-fix posts are not allowed.',
        )

    has_non_fix_blocked = _match_terms(combined_text, NON_FIX_BLOCKED_TERMS) is not None
    # Strictly require real fix/repair/service/work keywords in the ACTUAL post text (not in category or profession alone!)
    has_fix_keyword = _match_terms(combined_text, FIX_RELEVANT_TERMS) is not None

    is_violation = has_non_fix_blocked or (not has_fix_keyword)

    # 4. Optional Gemini AI verification when GEMINI_API_KEY is configured (never overrides a hard banned term)
    gemini_key = os.environ.get('GEMINI_API_KEY', '').strip()
    if gemini_key and combined_text and not has_non_fix_blocked:
        try:
            prompt = (
                'You are LocalFix content moderator. LocalFix ONLY allows posts/videos/stories about real '
                'repairs, fixes, maintenance, installations, construction, trades, crafts, tools, or legitimate services. '
                'REJECT any nude/naked/NSFW content, bad/illegal/adult professions (assassin, porn star, sex escort, etc.), '
                'or non-fix off-topic posts (memes, dancing, selfies, gossip, dating, scams). '
                f'Profession: "{clean_prof}". Caption: "{text}". Category: "{category}". '
                'Reply strictly with JSON: {"allowed": true/false, "reason": "short reason"}.'
            )
            body = json.dumps({
                'contents': [{'parts': [{'text': prompt}]}],
                'generationConfig': {'temperature': 0.0, 'maxOutputTokens': 80},
            }).encode('utf-8')
            req = urllib.request.Request(
                f'https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={gemini_key}',
                data=body,
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                gdata = json.loads(resp.read().decode('utf-8'))
            reply_txt = gdata['candidates'][0]['content']['parts'][0]['text']
            m = re.search(r'\{.*\}', reply_txt, re.S)
            if m:
                parsed = json.loads(m.group(0))
                if 'allowed' in parsed:
                    is_violation = not bool(parsed['allowed'])
        except Exception:
            pass

    if not is_violation:
        return None

    return _apply_moderation_strike(
        profile,
        content_type=content_type,
        caption=text,
        reason='Non-fix or off-topic post detected. LocalFix only allows posts about real fixes, repairs, trades, and legitimate services.',
    )


def _push_notification(recipient_email, actor_email, actor_name, notif_type, title, body='', ref_id=''):
    rec = (recipient_email or '').strip().lower()
    act = (actor_email or '').strip().lower()
    if not rec or (act and rec == act):
        return
    actor_avatar = ''
    if act:
        prof = UserProfile.objects.filter(email__iexact=act).first()
        if prof:
            actor_name = prof.name or actor_name
            actor_avatar = prof.avatar_url or ''
    Notification.objects.create(
        recipient_email=rec,
        actor_email=act,
        actor_name=actor_name or 'LocalFix Member',
        actor_avatar=actor_avatar,
        notif_type=notif_type,
        title=title[:160],
        body=body[:400],
        ref_id=str(ref_id or ''),
    )


@api_view(['GET', 'POST'])
@parser_classes([JSONParser, MultiPartParser, FormParser])
def feed_view(request):
    if request.method == 'GET':
        user_email = (request.query_params.get('email') or '').strip().lower()
        author_filter = (request.query_params.get('author_email') or '').strip().lower()
        posts = FeedPost.objects.all()
        if author_filter:
            posts = posts.filter(author_email__iexact=author_filter)
        liked_ids = set()
        if user_email:
            liked_ids = set(PostLike.objects.filter(user_email=user_email).values_list('post_id', flat=True))
        serialized = []
        now = timezone.now()
        profiles_by_email = {
            p.email.lower(): p for p in UserProfile.objects.all()
        }
        following_set = set()
        followers_of_me_set = set()
        team_set = set()
        if user_email:
            following_set = set(
                e.lower() for e in UserFollow.objects.filter(follower_email__iexact=user_email).values_list('following_email', flat=True)
            )
            followers_of_me_set = set(
                e.lower() for e in UserFollow.objects.filter(following_email__iexact=user_email).values_list('follower_email', flat=True)
            )
            team_set = set(
                e.lower() for e in TeamMember.objects.filter(employer_email__iexact=user_email).values_list('employee_email', flat=True)
            )
        follower_counts = {}
        for fe in UserFollow.objects.values_list('following_email', flat=True):
            k = (fe or '').lower()
            follower_counts[k] = follower_counts.get(k, 0) + 1

        for post in posts:
            if not _is_content_safe_for_public_feed(
                text=post.text,
                profession=post.badge_title,
                media_urls=[post.image_url, post.video_url],
            ):
                continue
            item = FeedPostSerializer(post).data
            item['liked_by_me'] = post.id in liked_ids
            em = (post.author_email or '').lower()
            author_prof = profiles_by_email.get(em)
            if author_prof and not _is_content_safe_for_public_feed(text='', profession=author_prof.trade):
                continue
            is_company = bool(
                author_prof and (author_prof.is_company_verified or author_prof.email.lower().endswith('@localfix.com'))
            )
            is_paid = bool(author_prof and author_prof.verified_until and author_prof.verified_until > now)
            item['author_is_verified'] = is_company or is_paid
            item['author_is_company'] = is_company
            item['author_role'] = author_prof.role if author_prof else 'Customer'
            item['author_profession'] = (author_prof.trade if author_prof and author_prof.trade else post.badge_title)
            item['author_is_following'] = em in following_set
            item['author_follows_me'] = em in followers_of_me_set
            item['author_in_my_team'] = em in team_set
            item['author_followers_count'] = follower_counts.get(em, 0)
            if author_prof and author_prof.avatar_url:
                item['author_avatar'] = author_prof.avatar_url
            serialized.append(item)
        return Response({'success': True, 'posts': serialized})

    author_email = (request.data.get('author_email') or '').strip().lower()
    caption_text = (request.data.get('text') or '').strip()
    badge_cat = (request.data.get('badge_title') or '').strip()
    profession = (request.data.get('profession') or '').strip()
    if not profession:
        return Response(
            {
                'success': False,
                'moderation_action': 'missing_profession',
                'error': 'Please enter your profession before posting (e.g. Electrician, Plumber, Tailor, Watchmaker).',
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    mod_block = _moderate_fixes_only_content(
        author_email,
        caption_text,
        'feed_post',
        category=badge_cat,
        profession=profession,
        media_urls=[request.data.get('image_url'), request.data.get('video_url')],
    )
    if mod_block is not None:
        return mod_block

    # Save valid custom profession to user's profile so everyone builds their real profession
    if author_email and profession:
        prof_obj = UserProfile.objects.filter(email__iexact=author_email).first()
        if prof_obj and prof_obj.trade != profession:
            prof_obj.trade = profession[:120]
            prof_obj.save(update_fields=['trade', 'updated_at'])

    post_payload = dict(request.data)
    post_payload['badge_title'] = profession[:120]
    serializer = FeedPostSerializer(data=post_payload)
    if serializer.is_valid():
        post = serializer.save()
        data = FeedPostSerializer(post).data
        data['liked_by_me'] = False
        return Response({'success': True, 'post': data}, status=status.HTTP_201_CREATED)
    return Response({'success': False, 'errors': serializer.errors}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['DELETE'])
def feed_delete_view(request, post_id):
    requester = (request.query_params.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    post = FeedPost.objects.filter(id=post_id).first()
    if not post:
        return Response({'success': False, 'error': 'Post not found.'}, status=status.HTTP_404_NOT_FOUND)
    if requester and post.author_email.lower() != requester:
        return Response({'success': False, 'error': 'You can only delete your own posts.'}, status=status.HTTP_403_FORBIDDEN)

    # Also remove any matching video on the Watch (Reels) page so deleted posts never linger on Watch!
    if post.video_url:
        VideoReel.objects.filter(video_url=post.video_url).delete()
    if post.author_email and post.text:
        VideoReel.objects.filter(creator_email__iexact=post.author_email, caption=post.text).delete()

    post.delete()
    return Response({'success': True})


@api_view(['DELETE'])
def reel_delete_view(request, reel_id):
    requester = (request.query_params.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    reel = VideoReel.objects.filter(id=reel_id).first()
    if not reel:
        return Response({'success': False, 'error': 'Video not found.'}, status=status.HTTP_404_NOT_FOUND)
    if requester and reel.creator_email.lower() != requester:
        return Response({'success': False, 'error': 'You can only delete your own videos.'}, status=status.HTTP_403_FORBIDDEN)

    # Also remove any matching video post on the Home feed
    if reel.video_url:
        FeedPost.objects.filter(video_url=reel.video_url).delete()
    if reel.creator_email and reel.caption:
        FeedPost.objects.filter(author_email__iexact=reel.creator_email, text=reel.caption).delete()

    reel.delete()
    return Response({'success': True})


@api_view(['POST'])
def feed_toggle_like(request, post_id):
    post = FeedPost.objects.filter(id=post_id).first()
    if not post:
        return Response({'success': False, 'error': 'Post not found.'}, status=status.HTTP_404_NOT_FOUND)
    user_email = (request.data.get('email') or 'guest@localfix.com').strip().lower()
    existing = PostLike.objects.filter(post=post, user_email=user_email).first()
    if existing:
        existing.delete()
        liked = False
    else:
        PostLike.objects.create(post=post, user_email=user_email)
        liked = True
        _push_notification(
            recipient_email=post.author_email,
            actor_email=user_email,
            actor_name=user_email.split('@')[0],
            notif_type='like',
            title='New Like on Your Fix Post',
            body=f'Liked your post: "{post.text[:80]}"',
            ref_id=post.id,
        )
    post.likes = PostLike.objects.filter(post=post).count()
    post.save(update_fields=['likes'])
    return Response({'success': True, 'liked': liked, 'likes': post.likes})


@api_view(['GET'])
def feed_likes_list_view(request, post_id):
    """Returns the exact list of people who liked a post/video (Facebook-style)."""
    post = FeedPost.objects.filter(id=post_id).first()
    if not post:
        return Response({'success': False, 'error': 'Post not found.'}, status=status.HTTP_404_NOT_FOUND)
    likes_qs = list(PostLike.objects.filter(post=post).order_by('-created_at'))
    emails = [l.user_email.lower() for l in likes_qs if l.user_email]
    seen_emails = set(emails)
    if post.video_url:
        matching_reels = VideoReel.objects.filter(video_url=post.video_url)
        if matching_reels.exists():
            for rlk in ReelLike.objects.filter(reel__in=matching_reels).order_by('-created_at'):
                rem = (rlk.user_email or '').lower()
                if rem and rem not in seen_emails:
                    seen_emails.add(rem)
                    emails.append(rem)
                    likes_qs.append(rlk)
    profiles = {p.email.lower(): p for p in UserProfile.objects.filter(email__in=emails)}
    likers = []
    for lk in likes_qs:
        em = (lk.user_email or '').lower()
        prof = profiles.get(em)
        likers.append({
            'email': em,
            'name': prof.full_name if prof and prof.full_name else (em.split('@')[0] if em else 'LocalFix User'),
            'avatar': prof.avatar_url if prof else '',
            'role': prof.role if prof else 'Customer',
            'trade': prof.trade if prof else '',
            'city': prof.city if prof else '',
            'is_verified': bool(prof and (prof.is_company_verified or (prof.verified_until and prof.verified_until > timezone.now()))),
            'created_at': lk.created_at.isoformat() if lk.created_at else '',
        })
    return Response({'success': True, 'count': len(likers), 'likers': likers})


@api_view(['GET'])
def reel_likes_list_view(request, reel_id):
    """Returns the exact list of people who liked a Watch video reel."""
    reel = VideoReel.objects.filter(id=reel_id).first()
    if not reel:
        return Response({'success': False, 'error': 'Reel not found.'}, status=status.HTTP_404_NOT_FOUND)
    likes_qs = ReelLike.objects.filter(reel=reel).order_by('-created_at')
    emails = [l.user_email.lower() for l in likes_qs if l.user_email]
    profiles = {p.email.lower(): p for p in UserProfile.objects.filter(email__in=emails)}
    likers = []
    for lk in likes_qs:
        em = (lk.user_email or '').lower()
        prof = profiles.get(em)
        likers.append({
            'email': em,
            'name': prof.full_name if prof and prof.full_name else (em.split('@')[0] if em else 'LocalFix User'),
            'avatar': prof.avatar_url if prof else '',
            'role': prof.role if prof else 'Customer',
            'trade': prof.trade if prof else '',
            'city': prof.city if prof else '',
            'is_verified': bool(prof and (prof.is_company_verified or (prof.verified_until and prof.verified_until > timezone.now()))),
            'created_at': lk.created_at.isoformat() if lk.created_at else '',
        })
    return Response({'success': True, 'count': len(likers), 'likers': likers})


@api_view(['GET', 'POST'])
def feed_comments_view(request, post_id):
    post = FeedPost.objects.filter(id=post_id).first()
    if not post:
        return Response({'success': False, 'error': 'Post not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        post_comments = list(PostCommentSerializer(PostComment.objects.filter(post=post), many=True).data)
        # Also merge any comments left on the synced Watch VideoReel so past videos on profiles show ALL comments!
        if post.video_url:
            matching_reels = VideoReel.objects.filter(video_url=post.video_url)
            if matching_reels.exists():
                seen = {(c.get('author_email', '').lower(), c.get('text', '').strip()) for c in post_comments}
                for rc in ReelComment.objects.filter(reel__in=matching_reels).order_by('created_at'):
                    key = ((rc.author_email or '').lower(), (rc.text or '').strip())
                    if key in seen:
                        continue
                    seen.add(key)
                    post_comments.append({
                        'id': rc.id,
                        'post': post.id,
                        'parent': None,
                        'author_name': rc.author_name,
                        'author_email': rc.author_email,
                        'author_avatar': rc.author_avatar,
                        'text': rc.text,
                        'created_at': rc.created_at.isoformat() if rc.created_at else '',
                    })
        return Response({'success': True, 'comments': post_comments})

    text = (request.data.get('text') or '').strip()
    if not text:
        return Response({'success': False, 'error': 'Comment text cannot be empty.'}, status=status.HTTP_400_BAD_REQUEST)

    parent_comment = None
    raw_parent = request.data.get('parent_id') or request.data.get('parent')
    if raw_parent not in (None, ''):
        try:
            parent_comment = PostComment.objects.filter(id=int(raw_parent), post=post).first()
            if parent_comment and parent_comment.parent_id:
                parent_comment = parent_comment.parent
        except (ValueError, TypeError):
            parent_comment = None

    comment = PostComment.objects.create(
        post=post,
        parent=parent_comment,
        author_name=(request.data.get('author_name') or 'LocalFix User').strip(),
        author_email=(request.data.get('author_email') or '').strip().lower(),
        author_avatar=(request.data.get('author_avatar') or '').strip(),
        text=text,
    )
    post.comments_count = PostComment.objects.filter(post=post).count()
    post.save(update_fields=['comments_count'])
    if parent_comment and parent_comment.author_email:
        _push_notification(
            recipient_email=parent_comment.author_email,
            actor_email=comment.author_email,
            actor_name=comment.author_name,
            notif_type='reply',
            title=f'{comment.author_name} replied to your comment',
            body=text[:140],
            ref_id=post.id,
        )
    _push_notification(
        recipient_email=post.author_email,
        actor_email=comment.author_email,
        actor_name=comment.author_name,
        notif_type='comment',
        title=f'{comment.author_name} commented on your fix post',
        body=text[:140],
        ref_id=post.id,
    )
    return Response(
        {'success': True, 'comment': PostCommentSerializer(comment).data, 'comments_count': post.comments_count},
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET', 'POST'])
@parser_classes([JSONParser, MultiPartParser, FormParser])
def reels_view(request):
    if request.method == 'GET':
        user_email = (request.query_params.get('email') or '').strip().lower()
        reels = VideoReel.objects.all()
        liked_ids = set()
        if user_email:
            liked_ids = set(ReelLike.objects.filter(user_email=user_email).values_list('reel_id', flat=True))
        profiles_by_email = {p.email.lower(): p for p in UserProfile.objects.all()}
        serialized = []
        for reel in reels:
            reel_combined = f"{reel.title or ''} {reel.caption or ''}".strip()
            if not _is_content_safe_for_public_feed(
                text=reel_combined,
                profession=reel.trade_tag,
                media_urls=[reel.video_url, reel.thumbnail_url],
            ):
                continue
            creator_prof = profiles_by_email.get((reel.creator_email or '').lower())
            if creator_prof and not _is_content_safe_for_public_feed(text='', profession=creator_prof.trade):
                continue
            item = VideoReelSerializer(reel).data
            item['liked_by_me'] = reel.id in liked_ids
            serialized.append(item)
        return Response({'success': True, 'reels': serialized})

    creator_email = (request.data.get('creator_email') or '').strip().lower()
    reel_text = f"{request.data.get('title') or ''} {request.data.get('caption') or ''}".strip()
    reel_cat = (request.data.get('trade_tag') or '').strip()
    profession = (request.data.get('profession') or reel_cat or '').strip()
    if not profession:
        return Response(
            {
                'success': False,
                'moderation_action': 'missing_profession',
                'error': 'Please enter your profession before posting a video.',
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    mod_block = _moderate_fixes_only_content(
        creator_email,
        reel_text,
        'video_reel',
        category=reel_cat,
        profession=profession,
        media_urls=[request.data.get('video_url'), request.data.get('thumbnail_url')],
    )
    if mod_block is not None:
        return mod_block

    if creator_email and profession:
        prof_obj = UserProfile.objects.filter(email__iexact=creator_email).first()
        if prof_obj and prof_obj.trade != profession:
            prof_obj.trade = profession[:120]
            prof_obj.save(update_fields=['trade', 'updated_at'])

    reel_payload = dict(request.data)
    reel_payload['trade_tag'] = profession[:60]
    serializer = VideoReelSerializer(data=reel_payload)
    if serializer.is_valid():
        reel = serializer.save()
        data = VideoReelSerializer(reel).data
        data['liked_by_me'] = False
        return Response({'success': True, 'reel': data}, status=status.HTTP_201_CREATED)
    return Response({'success': False, 'errors': serializer.errors}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
def reel_toggle_like(request, reel_id):
    reel = VideoReel.objects.filter(id=reel_id).first()
    if not reel:
        return Response({'success': False, 'error': 'Reel not found.'}, status=status.HTTP_404_NOT_FOUND)
    user_email = (request.data.get('email') or 'guest@localfix.com').strip().lower()
    existing = ReelLike.objects.filter(reel=reel, user_email=user_email).first()
    if existing:
        existing.delete()
        liked = False
    else:
        ReelLike.objects.create(reel=reel, user_email=user_email)
        liked = True
    reel.likes = ReelLike.objects.filter(reel=reel).count()
    reel.save(update_fields=['likes'])
    return Response({'success': True, 'liked': liked, 'likes': reel.likes})


@api_view(['GET', 'POST'])
def reel_comments_view(request, reel_id):
    reel = VideoReel.objects.filter(id=reel_id).first()
    if not reel:
        return Response({'success': False, 'error': 'Reel not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        comments = ReelComment.objects.filter(reel=reel)
        return Response({'success': True, 'comments': ReelCommentSerializer(comments, many=True).data})

    text = (request.data.get('text') or '').strip()
    if not text:
        return Response({'success': False, 'error': 'Comment text cannot be empty.'}, status=status.HTTP_400_BAD_REQUEST)

    parent_comment = None
    raw_parent = request.data.get('parent_id') or request.data.get('parent')
    if raw_parent not in (None, ''):
        try:
            parent_comment = ReelComment.objects.filter(id=int(raw_parent), reel=reel).first()
            if parent_comment and parent_comment.parent_id:
                parent_comment = parent_comment.parent
        except (ValueError, TypeError):
            parent_comment = None

    comment = ReelComment.objects.create(
        reel=reel,
        parent=parent_comment,
        author_name=(request.data.get('author_name') or 'LocalFix User').strip(),
        author_email=(request.data.get('author_email') or '').strip().lower(),
        text=text,
    )
    reel.comments_count = ReelComment.objects.filter(reel=reel).count()
    reel.save(update_fields=['comments_count'])
    return Response(
        {'success': True, 'comment': ReelCommentSerializer(comment).data, 'comments_count': reel.comments_count},
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET'])
def chat_conversations_view(request):
    my_email = (request.query_params.get('email') or '').strip().lower()
    if not my_email:
        return Response({'success': True, 'conversations': []})

    msgs = ChatMessage.objects.filter(
        Q(sender_email__iexact=my_email) | Q(receiver_email__iexact=my_email)
    ).order_by('-created_at')

    seen = {}
    for m in msgs:
        other_email = m.receiver_email.lower() if m.sender_email.lower() == my_email else m.sender_email.lower()
        other_name = m.receiver_name if m.sender_email.lower() == my_email else m.sender_name
        if other_email not in seen:
            profile = UserProfile.objects.filter(email__iexact=other_email).first()
            preview = m.text
            if not preview:
                if m.message_type == 'image':
                    preview = '📷 Photo'
                elif m.message_type == 'voice':
                    preview = f'🎤 Voice note ({m.audio_duration_sec}s)'
            is_verified = False
            if profile:
                is_verified = bool(
                    profile.is_company_verified
                    or profile.email.lower().endswith('@localfix.com')
                    or (profile.verified_until and profile.verified_until > timezone.now())
                )
            unread_in_conv = ChatMessage.objects.filter(
                sender_email__iexact=other_email,
                receiver_email__iexact=my_email,
                is_read=False,
            ).exclude(sender_email__iexact=my_email).count()
            is_online_now = False
            last_seen_iso = None
            if profile:
                last_seen_iso = profile.last_seen_at.isoformat() if profile.last_seen_at else (
                    profile.updated_at.isoformat() if profile.updated_at else None
                )
                if profile.is_online and profile.last_seen_at:
                    is_online_now = (timezone.now() - profile.last_seen_at) <= timedelta(seconds=120)
            seen[other_email] = {
                'counterpart_email': other_email,
                'counterpart_name': 'Saved Messages (You)' if other_email == my_email else (profile.name if profile else other_name),
                'counterpart_role': profile.trade if profile else 'Member',
                'counterpart_account_role': profile.role if profile else 'Customer',
                'counterpart_avatar': profile.avatar_url if profile else '',
                'counterpart_is_verified': is_verified,
                'counterpart_is_online': is_online_now,
                'counterpart_last_seen_at': last_seen_iso,
                'unread_count': unread_in_conv,
                'last_message': preview,
                'last_message_time': m.created_at.isoformat(),
            }

    return Response({'success': True, 'conversations': list(seen.values())})


@api_view(['GET', 'POST'])
def chat_messages_view(request):
    if request.method == 'GET':
        u1 = (request.query_params.get('user1') or '').strip().lower()
        u2 = (request.query_params.get('user2') or '').strip().lower()
        if not u1 or not u2:
            return Response({'success': True, 'messages': []})
        # Mark messages sent by u2 to u1 (viewer) as read when opening the chat!
        if u1 != u2:
            ChatMessage.objects.filter(
                sender_email__iexact=u2,
                receiver_email__iexact=u1,
                is_read=False,
            ).update(is_read=True)
        qs = ChatMessage.objects.filter(
            (Q(sender_email__iexact=u1) & Q(receiver_email__iexact=u2))
            | (Q(sender_email__iexact=u2) & Q(receiver_email__iexact=u1))
        ).order_by('created_at')
        return Response({'success': True, 'messages': ChatMessageSerializer(qs, many=True).data})

    sender_email = (request.data.get('sender_email') or '').strip().lower()
    receiver_email = (request.data.get('receiver_email') or '').strip().lower()
    text = (request.data.get('text') or '').strip()
    message_type = (request.data.get('message_type') or 'text').strip().lower()
    media_url = (request.data.get('media_url') or '').strip()
    try:
        audio_duration_sec = int(request.data.get('audio_duration_sec') or 0)
    except (TypeError, ValueError):
        audio_duration_sec = 0

    if not sender_email or not receiver_email or (not text and not media_url):
        return Response(
            {'success': False, 'error': 'sender_email, receiver_email, and text or media_url are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    msg = ChatMessage.objects.create(
        sender_email=sender_email,
        sender_name=(request.data.get('sender_name') or sender_email.split('@')[0]).strip(),
        receiver_email=receiver_email,
        receiver_name=(request.data.get('receiver_name') or receiver_email.split('@')[0]).strip(),
        text=text,
        message_type=message_type if message_type in ('text', 'image', 'voice') else 'text',
        media_url=media_url,
        audio_duration_sec=audio_duration_sec,
        is_read=(sender_email == receiver_email),
    )
    msg_preview = text if text else ('📷 Sent a photo' if msg.message_type == 'image' else '🎤 Sent a voice note')
    _push_notification(
        recipient_email=receiver_email,
        actor_email=sender_email,
        actor_name=msg.sender_name,
        notif_type='message',
        title=f'New message from {msg.sender_name}',
        body=msg_preview[:140],
        ref_id=msg.id,
    )
    return Response({'success': True, 'message': ChatMessageSerializer(msg).data}, status=status.HTTP_201_CREATED)


@api_view(['DELETE'])
def chat_message_delete_view(request, msg_id):
    requester = (request.query_params.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    msg = ChatMessage.objects.filter(id=msg_id).first()
    if not msg:
        return Response({'success': False, 'error': 'Message not found.'}, status=status.HTTP_404_NOT_FOUND)
    if requester and msg.sender_email.lower() != requester:
        return Response({'success': False, 'error': 'You can only delete your own messages.'}, status=status.HTTP_403_FORBIDDEN)
    msg.delete()
    return Response({'success': True})


@api_view(['GET'])
def chat_unread_count_view(request):
    my_email = (request.query_params.get('email') or '').strip().lower()
    if not my_email:
        return Response({'success': True, 'unread_count': 0})
    unread = ChatMessage.objects.filter(
        receiver_email__iexact=my_email,
        is_read=False,
    ).exclude(sender_email__iexact=my_email).count()
    return Response({'success': True, 'unread_count': unread})


@api_view(['GET'])
def nearby_artisans_view(request):
    city = (request.query_params.get('city') or '').strip()
    exclude_email = (request.query_params.get('excludeEmail') or '').strip().lower()
    qs = UserProfile.objects.all().order_by('-created_at')
    if exclude_email:
        qs = qs.exclude(email__iexact=exclude_email)
    if city:
        city_matches = qs.filter(city__icontains=city.split(',')[0].strip())
        if city_matches.exists():
            qs = city_matches
    return Response({
        'success': True,
        'count': qs.count(),
        'artisans': UserProfileSerializer(qs, many=True).data,
    })


@api_view(['GET'])
def escrow_summary_view(request):
    contracts = EscrowContract.objects.all()
    total = sum(float(c.amount_usd) for c in contracts)
    return Response({
        'success': True,
        'vault_balance_usd': total,
        'active_contracts': contracts.count(),
        'contracts': EscrowContractSerializer(contracts, many=True).data,
    })


def _serialize_call(call):
    try:
        offer = json.loads(call.offer_sdp) if call.offer_sdp else None
    except Exception:
        offer = None
    try:
        answer = json.loads(call.answer_sdp) if call.answer_sdp else None
    except Exception:
        answer = None
    try:
        caller_cands = json.loads(call.caller_candidates) if call.caller_candidates else []
    except Exception:
        caller_cands = []
    try:
        callee_cands = json.loads(call.callee_candidates) if call.callee_candidates else []
    except Exception:
        callee_cands = []

    return {
        'id': call.id,
        'caller_email': call.caller_email,
        'caller_name': call.caller_name,
        'caller_avatar': call.caller_avatar,
        'callee_email': call.callee_email,
        'callee_name': call.callee_name,
        'callee_avatar': call.callee_avatar,
        'is_video': call.is_video,
        'status': call.status,
        'offer': offer,
        'answer': answer,
        'caller_candidates': caller_cands,
        'callee_candidates': callee_cands,
        'created_at': call.created_at.isoformat(),
    }


@api_view(['POST'])
def call_start_view(request):
    caller_email = (request.data.get('caller_email') or '').strip().lower()
    callee_email = (request.data.get('callee_email') or '').strip().lower()
    offer = request.data.get('offer')
    if not caller_email or not callee_email or not offer:
        return Response(
            {'success': False, 'error': 'caller_email, callee_email, and WebRTC offer are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # End any previous stale ringing calls between the same peers
    CallSession.objects.filter(
        caller_email__iexact=caller_email,
        callee_email__iexact=callee_email,
        status='ringing',
    ).update(status='ended')

    call = CallSession.objects.create(
        caller_email=caller_email,
        caller_name=(request.data.get('caller_name') or caller_email.split('@')[0]).strip(),
        caller_avatar=(request.data.get('caller_avatar') or '').strip(),
        callee_email=callee_email,
        callee_name=(request.data.get('callee_name') or callee_email.split('@')[0]).strip(),
        callee_avatar=(request.data.get('callee_avatar') or '').strip(),
        is_video=bool(request.data.get('is_video', True)),
        status='ringing',
        offer_sdp=json.dumps(offer),
    )
    _push_notification(
        recipient_email=callee_email,
        actor_email=caller_email,
        actor_name=call.caller_name,
        notif_type='call',
        title=f"{'Video' if call.is_video else 'Voice'} Call from {call.caller_name}",
        body=f"{call.caller_name} tried to call you.",
        ref_id=call.id,
    )
    return Response({'success': True, 'call': _serialize_call(call)}, status=status.HTTP_201_CREATED)


@api_view(['GET'])
def call_incoming_view(request):
    email = (request.query_params.get('email') or '').strip().lower()
    if not email:
        return Response({'success': True, 'call': None})
    cutoff = timezone.now() - timedelta(seconds=90)
    call = CallSession.objects.filter(
        callee_email__iexact=email,
        status='ringing',
        created_at__gte=cutoff,
    ).first()
    return Response({'success': True, 'call': _serialize_call(call) if call else None})


@api_view(['GET'])
def call_detail_view(request, call_id):
    call = CallSession.objects.filter(id=call_id).first()
    if not call:
        return Response({'success': False, 'error': 'Call not found.'}, status=status.HTTP_404_NOT_FOUND)
    return Response({'success': True, 'call': _serialize_call(call)})


@api_view(['POST'])
def call_answer_view(request, call_id):
    call = CallSession.objects.filter(id=call_id).first()
    if not call:
        return Response({'success': False, 'error': 'Call not found.'}, status=status.HTTP_404_NOT_FOUND)
    answer = request.data.get('answer')
    if not answer:
        return Response({'success': False, 'error': 'WebRTC answer is required.'}, status=status.HTTP_400_BAD_REQUEST)
    call.answer_sdp = json.dumps(answer)
    call.status = 'accepted'
    call.save(update_fields=['answer_sdp', 'status', 'updated_at'])
    return Response({'success': True, 'call': _serialize_call(call)})


@api_view(['POST'])
def call_ice_view(request, call_id):
    call = CallSession.objects.filter(id=call_id).first()
    if not call:
        return Response({'success': False, 'error': 'Call not found.'}, status=status.HTTP_404_NOT_FOUND)
    role = (request.data.get('role') or 'caller').strip().lower()
    candidate = request.data.get('candidate')
    if not candidate:
        return Response({'success': False, 'error': 'ICE candidate is required.'}, status=status.HTTP_400_BAD_REQUEST)

    field = 'caller_candidates' if role == 'caller' else 'callee_candidates'
    try:
        current = json.loads(getattr(call, field) or '[]')
    except Exception:
        current = []
    current.append(candidate)
    setattr(call, field, json.dumps(current))
    call.save(update_fields=[field, 'updated_at'])
    return Response({'success': True, 'count': len(current)})


@api_view(['POST'])
def call_end_view(request, call_id):
    call = CallSession.objects.filter(id=call_id).first()
    if not call:
        return Response({'success': False, 'error': 'Call not found.'}, status=status.HTTP_404_NOT_FOUND)
    new_status = (request.data.get('status') or 'ended').strip().lower()
    if new_status not in ('ended', 'rejected'):
        new_status = 'ended'
    call.status = new_status
    call.save(update_fields=['status', 'updated_at'])
    return Response({'success': True, 'status': call.status})


# ---- 24-HOUR WORK & JOB STORIES ----

def _serialize_story(story, profiles_by_email, following_set, now):
    em = (story.author_email or '').lower()
    prof = profiles_by_email.get(em)
    is_company = bool(prof and (prof.is_company_verified or prof.email.lower().endswith('@localfix.com')))
    is_paid = bool(prof and prof.verified_until and prof.verified_until > now)
    remaining_sec = max(0, int((story.expires_at - now).total_seconds()))
    return {
        'id': story.id,
        'author_email': story.author_email,
        'author_name': prof.name if prof else story.author_name,
        'author_avatar': (prof.avatar_url if prof and prof.avatar_url else story.author_avatar),
        'author_role': (prof.trade if prof and prof.trade else story.author_role),
        'author_is_verified': is_company or is_paid,
        'author_is_company': is_company,
        'author_is_following': em in following_set,
        'media_url': story.media_url,
        'is_video': story.is_video,
        'caption': story.caption,
        'location': story.location,
        'views_count': story.views_count,
        'created_at': story.created_at.isoformat(),
        'expires_at': story.expires_at.isoformat(),
        'remaining_hours': max(1, remaining_sec // 3600),
    }


@api_view(['GET', 'POST'])
@parser_classes([JSONParser, MultiPartParser, FormParser])
def stories_view(request):
    now = timezone.now()
    if request.method == 'GET':
        viewer_email = (request.query_params.get('email') or '').strip().lower()
        active_stories = UserStory.objects.filter(expires_at__gt=now).order_by('-created_at')
        profiles_by_email = {p.email.lower(): p for p in UserProfile.objects.all()}
        following_set = set()
        team_set = set()
        if viewer_email:
            following_set = set(
                e.lower() for e in UserFollow.objects.filter(follower_email__iexact=viewer_email).values_list('following_email', flat=True)
            )
            emp_emails = set(
                e.lower() for e in TeamMember.objects.filter(employer_email__iexact=viewer_email).values_list('employee_email', flat=True)
            )
            boss_emails = set(
                e.lower() for e in TeamMember.objects.filter(employee_email__iexact=viewer_email).values_list('employer_email', flat=True)
            )
            team_set = emp_emails | boss_emails
            allowed_authors = following_set | team_set | {viewer_email}
            active_stories = [s for s in active_stories if (s.author_email or '').strip().lower() in allowed_authors]
        items = [
            _serialize_story(s, profiles_by_email, following_set, now)
            for s in active_stories
            if _is_content_safe_for_public_feed(text=s.caption, profession=s.author_role, media_urls=[s.media_url])
        ]
        return Response({'success': True, 'stories': items})

    author_email = (request.data.get('author_email') or '').strip().lower()
    media_url = (request.data.get('media_url') or '').strip()
    caption = (request.data.get('caption') or '').strip()
    if not author_email or (not media_url and not caption):
        return Response(
            {'success': False, 'error': 'author_email and either media_url or caption are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    mod_block = _moderate_fixes_only_content(author_email, caption, 'story', media_urls=[media_url])
    if mod_block is not None:
        return mod_block

    story = UserStory.objects.create(
        author_email=author_email,
        author_name=(request.data.get('author_name') or author_email.split('@')[0]).strip(),
        author_avatar=(request.data.get('author_avatar') or '').strip(),
        author_role=(request.data.get('author_role') or 'Member').strip(),
        media_url=media_url,
        is_video=bool(request.data.get('is_video', False)),
        caption=caption,
        location=(request.data.get('location') or '').strip(),
        expires_at=now + timedelta(hours=24),
    )
    profiles_by_email = {p.email.lower(): p for p in UserProfile.objects.filter(email__iexact=author_email)}
    return Response(
        {'success': True, 'story': _serialize_story(story, profiles_by_email, set(), now)},
        status=status.HTTP_201_CREATED,
    )


@api_view(['POST'])
def story_mark_view(request, story_id):
    story = UserStory.objects.filter(id=story_id).first()
    if not story:
        return Response({'success': False, 'error': 'Story not found.'}, status=status.HTTP_404_NOT_FOUND)
    viewer_email = (request.data.get('viewer_email') or '').strip().lower()
    viewer_name = (request.data.get('viewer_name') or '').strip()
    viewer_avatar = (request.data.get('viewer_avatar') or '').strip()

    if viewer_email and viewer_email != (story.author_email or '').lower():
        prof = UserProfile.objects.filter(email__iexact=viewer_email).first()
        _, created = StoryView.objects.update_or_create(
            story=story,
            viewer_email=viewer_email,
            defaults={
                'viewer_name': prof.name if prof else (viewer_name or viewer_email.split('@')[0]),
                'viewer_avatar': (prof.avatar_url if prof and prof.avatar_url else viewer_avatar),
            },
        )
        story.views_count = StoryView.objects.filter(story=story).count()
        story.save(update_fields=['views_count'])
        if created:
            _push_notification(
                recipient_email=story.author_email,
                actor_email=viewer_email,
                actor_name=prof.name if prof else (viewer_name or viewer_email.split('@')[0]),
                notif_type='story_view',
                title='Viewed Your 24h Story',
                body='Checked out your 24-hour work story.',
                ref_id=story.id,
            )
    elif not viewer_email:
        story.views_count += 1
        story.save(update_fields=['views_count'])
    return Response({'success': True, 'views_count': story.views_count})


@api_view(['GET'])
def story_viewers_view(request, story_id):
    story = UserStory.objects.filter(id=story_id).first()
    if not story:
        return Response({'success': False, 'error': 'Story not found.'}, status=status.HTTP_404_NOT_FOUND)
    views = StoryView.objects.filter(story=story).order_by('-viewed_at')
    data = [
        {
            'email': v.viewer_email,
            'name': v.viewer_name,
            'avatar': v.viewer_avatar,
            'viewed_at': v.viewed_at.isoformat(),
        }
        for v in views
    ]
    return Response({'success': True, 'count': len(data), 'viewers': data})


@api_view(['DELETE'])
def story_delete_view(request, story_id):
    story = UserStory.objects.filter(id=story_id).first()
    if not story:
        return Response({'success': False, 'error': 'Story not found.'}, status=status.HTTP_404_NOT_FOUND)
    story.delete()
    return Response({'success': True})


# ---- FOLLOW PRO ----

@api_view(['POST'])
def follow_toggle_view(request):
    follower = (request.data.get('follower_email') or '').strip().lower()
    following = (request.data.get('following_email') or '').strip().lower()
    if not follower or not following or follower == following:
        return Response(
            {'success': False, 'error': 'Valid distinct follower_email and following_email are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    existing = UserFollow.objects.filter(follower_email__iexact=follower, following_email__iexact=following).first()
    if existing:
        existing.delete()
        is_following = False
    else:
        UserFollow.objects.create(follower_email=follower, following_email=following)
        is_following = True
        _push_notification(
            recipient_email=following,
            actor_email=follower,
            actor_name=follower.split('@')[0],
            notif_type='follow',
            title='New Follower',
            body='Started following your LocalFix profile!',
        )

    followers_count = UserFollow.objects.filter(following_email__iexact=following).count()
    following_count = UserFollow.objects.filter(follower_email__iexact=follower).count()
    return Response({
        'success': True,
        'is_following': is_following,
        'followers_count': followers_count,
        'following_count': following_count,
    })


# ---- EMPLOYER'S "MY TEAM" ----

@api_view(['GET'])
def team_list_view(request):
    employer_email = (request.query_params.get('employer_email') or '').strip().lower()
    if not employer_email:
        return Response({'success': True, 'team': []})
    members = TeamMember.objects.filter(employer_email__iexact=employer_email)
    emails = [m.employee_email.lower() for m in members]
    profiles = {p.email.lower(): p for p in UserProfile.objects.filter(email__in=emails)}
    result = []
    for m in members:
        p = profiles.get(m.employee_email.lower())
        if p:
            item = UserProfileSerializer(p).data
            item['team_label'] = m.label
            item['in_my_team'] = True
            result.append(item)
    return Response({'success': True, 'count': len(result), 'team': result})


@api_view(['POST'])
def team_toggle_view(request):
    employer = (request.data.get('employer_email') or '').strip().lower()
    employee = (request.data.get('employee_email') or '').strip().lower()
    label = (request.data.get('label') or 'Team Employee').strip()
    if not employer or not employee or employer == employee:
        return Response(
            {'success': False, 'error': 'Valid distinct employer_email and employee_email are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    existing = TeamMember.objects.filter(employer_email__iexact=employer, employee_email__iexact=employee).first()
    if existing:
        existing.delete()
        in_team = False
    else:
        TeamMember.objects.create(employer_email=employer, employee_email=employee, label=label)
        in_team = True
        _push_notification(
            recipient_email=employee,
            actor_email=employer,
            actor_name=employer.split('@')[0],
            notif_type='team',
            title='Added to Employer Team',
            body=f'Added you to their My Team list ({label}).',
        )

    team_count = TeamMember.objects.filter(employer_email__iexact=employer).count()
    return Response({'success': True, 'in_team': in_team, 'team_count': team_count})


# ---- REAL PERSISTENT NOTIFICATIONS ----

@api_view(['GET'])
def notifications_view(request):
    my_email = (request.query_params.get('email') or '').strip().lower()
    if not my_email:
        return Response({'success': True, 'unread_count': 0, 'notifications': []})
    if (request.query_params.get('active') or '').strip() == '1':
        UserProfile.objects.filter(email__iexact=my_email).update(
            is_online=True,
            last_seen_at=timezone.now(),
        )
    qs = Notification.objects.filter(recipient_email__iexact=my_email)[:60]
    unread_count = Notification.objects.filter(recipient_email__iexact=my_email, is_read=False).count()
    following_set = set(
        e.lower() for e in UserFollow.objects.filter(follower_email__iexact=my_email).values_list('following_email', flat=True)
    )
    items = [
        {
            'id': n.id,
            'actor_email': n.actor_email,
            'actor_name': n.actor_name,
            'actor_avatar': n.actor_avatar,
            'notif_type': n.notif_type,
            'title': n.title,
            'body': n.body,
            'ref_id': n.ref_id,
            'is_read': n.is_read,
            'is_following_actor': (n.actor_email or '').strip().lower() in following_set,
            'created_at': n.created_at.isoformat(),
        }
        for n in qs
    ]
    return Response({'success': True, 'unread_count': unread_count, 'notifications': items})


@api_view(['POST'])
def notifications_mark_read_view(request):
    my_email = (request.data.get('email') or '').strip().lower()
    notif_id = request.data.get('id')
    if notif_id:
        Notification.objects.filter(id=notif_id).update(is_read=True)
    elif my_email:
        Notification.objects.filter(recipient_email__iexact=my_email, is_read=False).update(is_read=True)
    unread_count = Notification.objects.filter(recipient_email__iexact=my_email, is_read=False).count() if my_email else 0
    return Response({'success': True, 'unread_count': unread_count})


# ---- REAL-TIME USER PRESENCE (ONLINE / OFFLINE + LAST SEEN) ----

@api_view(['POST'])
def presence_update_view(request):
    email = (request.data.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    if not email:
        return Response({'success': False, 'error': 'email is required.'}, status=status.HTTP_400_BAD_REQUEST)
    is_online = bool(request.data.get('is_online', True))
    now = timezone.now()
    profile = UserProfile.objects.filter(email__iexact=email).first()
    if not profile:
        return Response({'success': False, 'error': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)
    profile.is_online = is_online
    profile.last_seen_at = now
    profile.save(update_fields=['is_online', 'last_seen_at'])
    return Response({
        'success': True,
        'is_online': is_online,
        'last_seen_at': now.isoformat(),
    })


# ---- REAL-TIME LIVE STREAMS (DISCOVERY, HOSTING, VIEWER SYNC & FOLLOWER/TEAM ALERTS) ----

def _serialize_live_stream(session, following_set=None, team_set=None, profiles_by_email=None):
    em = (session.host_email or '').strip().lower()
    prof = (profiles_by_email or {}).get(em)
    is_verified = False
    if prof:
        is_verified = bool(
            prof.is_company_verified
            or em.endswith('@localfix.com')
            or (prof.verified_until and prof.verified_until > timezone.now())
        )
    try:
        comments = json.loads(session.comments_json or '[]')
        if not isinstance(comments, list):
            comments = []
    except Exception:
        comments = []
    try:
        events = json.loads(session.events_json or '[]')
        if not isinstance(events, list):
            events = []
    except Exception:
        events = []
    try:
        guest_requests = json.loads(session.guest_requests_json or '[]')
        if not isinstance(guest_requests, list):
            guest_requests = []
    except Exception:
        guest_requests = []
    try:
        cohosts = json.loads(session.cohosts_json or '[]')
        if not isinstance(cohosts, list):
            cohosts = []
    except Exception:
        cohosts = []
    # Backwards-compat: if legacy cohost_email is set but cohosts list is empty, mirror it
    if not cohosts and session.cohost_email:
        cohosts = [{
            'email': session.cohost_email,
            'name': session.cohost_name or session.cohost_email.split('@')[0],
            'avatar': session.cohost_avatar or '',
            'points': session.battle_guest_points,
            'is_muted': False,
            'seat_index': 1,
        }]
    return {
        'id': session.id,
        'host_email': session.host_email,
        'host_name': (prof.name if prof and prof.name else session.host_name),
        'host_avatar': (prof.avatar_url if prof and prof.avatar_url else session.host_avatar),
        'host_role': (prof.role if prof else session.host_role),
        'host_trade': (prof.trade if prof and prof.trade else session.host_trade),
        'host_city': (prof.city if prof and prof.city else session.host_city),
        'host_is_verified': is_verified,
        'title': session.title,
        'fixer_group': session.fixer_group or 'All Fixers',
        'room_mode': session.room_mode or 'video',
        'is_active': session.is_active,
        'viewer_count': session.viewer_count,
        'likes_count': session.likes_count,
        'shares_count': session.shares_count,
        'gift_coins': session.gift_coins,
        'comments': comments[-50:],
        'events': events[-40:],
        'cohost_mode': session.cohost_mode or 'none',
        'cohost_email': session.cohost_email or '',
        'cohost_name': session.cohost_name or '',
        'cohost_avatar': session.cohost_avatar or '',
        'cohosts': cohosts[:7],
        'battle_host_points': session.battle_host_points,
        'battle_guest_points': session.battle_guest_points,
        'battle_ends_at': session.battle_ends_at.isoformat() if session.battle_ends_at else None,
        'guest_requests': guest_requests[-20:],
        'started_at': session.started_at.isoformat(),
        'last_heartbeat_at': session.last_heartbeat_at.isoformat(),
        'is_following': em in (following_set or set()),
        'in_my_team': em in (team_set or set()),
    }


@api_view(['GET'])
def live_streams_list_view(request):
    viewer_email = (request.query_params.get('viewerEmail') or request.query_params.get('email') or '').strip().lower()
    cutoff = timezone.now() - timedelta(seconds=45)
    # Auto-expire stale streams whose host stopped sending heartbeats (strictly live-now only!)
    LiveStreamSession.objects.filter(is_active=True, last_heartbeat_at__lt=cutoff).update(
        is_active=False,
        ended_at=timezone.now(),
    )
    active_qs = LiveStreamSession.objects.filter(is_active=True).order_by('-started_at')

    following_set = set()
    team_set = set()
    if viewer_email:
        following_set = set(
            e.lower() for e in UserFollow.objects.filter(follower_email__iexact=viewer_email).values_list('following_email', flat=True)
        )
        # Include both employees I added to My Team AND employers who added me to their team
        emp_emails = set(
            e.lower() for e in TeamMember.objects.filter(employer_email__iexact=viewer_email).values_list('employee_email', flat=True)
        )
        boss_emails = set(
            e.lower() for e in TeamMember.objects.filter(employee_email__iexact=viewer_email).values_list('employer_email', flat=True)
        )
        team_set = emp_emails | boss_emails

    host_emails = [s.host_email.lower() for s in active_qs]
    profiles_by_email = {p.email.lower(): p for p in UserProfile.objects.filter(email__in=host_emails)}

    items = [
        _serialize_live_stream(s, following_set=following_set, team_set=team_set, profiles_by_email=profiles_by_email)
        for s in active_qs
    ]
    return Response({'success': True, 'count': len(items), 'streams': items})


@api_view(['POST'])
def live_stream_start_view(request):
    host_email = (request.data.get('host_email') or request.headers.get('X-User-Email') or '').strip().lower()
    if not host_email:
        return Response({'success': False, 'error': 'host_email is required.'}, status=status.HTTP_400_BAD_REQUEST)

    profile = UserProfile.objects.filter(email__iexact=host_email).first()
    host_name = (request.data.get('host_name') or (profile.name if profile else host_email.split('@')[0])).strip()
    host_avatar = (request.data.get('host_avatar') or (profile.avatar_url if profile else '')).strip()
    host_role = (request.data.get('host_role') or (profile.role if profile else 'Member')).strip()
    host_trade = (request.data.get('host_trade') or (profile.trade if profile else 'Verified Member')).strip()
    host_city = (request.data.get('host_city') or (profile.city if profile else '')).strip()
    title = (request.data.get('title') or f'Live Fix with {host_name}').strip()[:160]
    fixer_group = (request.data.get('fixer_group') or 'All Fixers').strip()[:64]
    room_mode = (request.data.get('room_mode') or 'video').strip().lower()
    if room_mode not in ('video', 'multiplayer', 'voice_stage'):
        room_mode = 'video'

    now = timezone.now()
    # Mark host online
    if profile:
        profile.is_online = True
        profile.last_seen_at = now
        profile.save(update_fields=['is_online', 'last_seen_at'])

    # End any previous active stream by this host
    LiveStreamSession.objects.filter(host_email__iexact=host_email, is_active=True).update(
        is_active=False,
        ended_at=now,
    )

    initial_comments = [
        {
            'user': 'LocalFix Live',
            'text': (
                f'🎙️ {host_name} started a Voice Group Call! Request Mic to come up and talk.'
                if room_mode == 'voice_stage'
                else (
                    f'🎮 {host_name} started a 4-Player Live Room! Request to join a player seat!'
                    if room_mode == 'multiplayer'
                    else f'{host_name} just went LIVE! Tap Heart to send likes or Gift to send Worker Tools!'
                )
            ),
            'is_gift': False,
        }
    ]
    session = LiveStreamSession.objects.create(
        host_email=host_email,
        host_name=host_name,
        host_avatar=host_avatar,
        host_role=host_role,
        host_trade=host_trade,
        host_city=host_city,
        title=title,
        fixer_group=fixer_group,
        room_mode=room_mode,
        is_active=True,
        viewer_count=1,
        likes_count=0,
        gift_coins=0,
        comments_json=json.dumps(initial_comments),
        last_heartbeat_at=now,
    )

    # Notify team members, followers, people the host follows, AND other LocalFix users so everyone knows when someone goes live!
    follower_emails = set(
        e.lower() for e in UserFollow.objects.filter(following_email__iexact=host_email).values_list('follower_email', flat=True)
    )
    following_emails = set(
        e.lower() for e in UserFollow.objects.filter(follower_email__iexact=host_email).values_list('following_email', flat=True)
    )
    employer_emails = set(
        e.lower() for e in TeamMember.objects.filter(employee_email__iexact=host_email).values_list('employer_email', flat=True)
    )
    employee_emails = set(
        e.lower() for e in TeamMember.objects.filter(employer_email__iexact=host_email).values_list('employee_email', flat=True)
    )
    all_user_emails = set(
        e.lower() for e in UserProfile.objects.exclude(email__iexact=host_email).order_by('-last_seen_at')[:150].values_list('email', flat=True)
    )
    recipients = (follower_emails | following_emails | employer_emails | employee_emails | all_user_emails) - {host_email}

    for rec in recipients:
        if rec in employer_emails or rec in employee_emails:
            relation = 'Your team member'
        elif rec in follower_emails:
            relation = 'Someone you follow'
        elif rec in following_emails:
            relation = 'Your follower'
        else:
            relation = 'Live on LocalFix'
        _push_notification(
            recipient_email=rec,
            actor_email=host_email,
            actor_name=host_name,
            notif_type='live',
            title=f'🔴 {host_name} is LIVE now!',
            body=f'{relation} started a live stream: "{title}". Tap to watch live!',
            ref_id=str(session.id),
        )

    profiles_by_email = {host_email: profile} if profile else {}
    return Response(
        {
            'success': True,
            'notified_count': len(recipients),
            'stream': _serialize_live_stream(session, profiles_by_email=profiles_by_email),
        },
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET'])
def live_stream_detail_view(request, stream_id):
    session = LiveStreamSession.objects.filter(id=stream_id).first()
    if not session:
        return Response({'success': False, 'error': 'Live stream not found.'}, status=status.HTTP_404_NOT_FOUND)
    cutoff = timezone.now() - timedelta(seconds=120)
    if session.is_active and session.last_heartbeat_at < cutoff:
        session.is_active = False
        session.ended_at = timezone.now()
        session.save(update_fields=['is_active', 'ended_at'])
    prof = UserProfile.objects.filter(email__iexact=session.host_email).first()
    profiles_by_email = {session.host_email.lower(): prof} if prof else {}
    return Response({'success': True, 'stream': _serialize_live_stream(session, profiles_by_email=profiles_by_email)})


@api_view(['POST'])
def live_stream_heartbeat_view(request, stream_id):
    session = LiveStreamSession.objects.filter(id=stream_id, is_active=True).first()
    if not session:
        return Response({'success': False, 'error': 'Live stream ended.'}, status=status.HTTP_404_NOT_FOUND)
    now = timezone.now()
    session.last_heartbeat_at = now
    session.save(update_fields=['last_heartbeat_at'])
    UserProfile.objects.filter(email__iexact=session.host_email).update(is_online=True, last_seen_at=now)
    return Response({'success': True, 'stream': _serialize_live_stream(session)})


@api_view(['POST'])
def live_stream_join_view(request, stream_id):
    session = LiveStreamSession.objects.filter(id=stream_id, is_active=True).first()
    if not session:
        return Response({'success': False, 'error': 'Live stream is no longer active.'}, status=status.HTTP_404_NOT_FOUND)
    viewer_name = (request.data.get('viewer_name') or '').strip()
    session.viewer_count = max(1, session.viewer_count + 1)
    if viewer_name:
        try:
            comments = json.loads(session.comments_json or '[]')
        except Exception:
            comments = []
        comments.append({'user': viewer_name, 'text': 'joined the live stream 👋', 'is_gift': False})
        session.comments_json = json.dumps(comments[-60:])
    session.save(update_fields=['viewer_count', 'comments_json'])
    return Response({'success': True, 'stream': _serialize_live_stream(session)})


@api_view(['POST'])
def live_stream_leave_view(request, stream_id):
    session = LiveStreamSession.objects.filter(id=stream_id).first()
    if not session:
        return Response({'success': True})
    viewer_name = (request.data.get('viewer_name') or '').strip()
    viewer_email = (request.data.get('viewer_email') or '').strip().lower()
    session.viewer_count = max(1, session.viewer_count - 1)
    update_fields = ['viewer_count']

    if viewer_name or viewer_email:
        display_name = viewer_name or viewer_email.split('@')[0] or 'Viewer'
        try:
            comments = json.loads(session.comments_json or '[]')
            if not isinstance(comments, list):
                comments = []
        except Exception:
            comments = []
        try:
            events = json.loads(session.events_json or '[]')
            if not isinstance(events, list):
                events = []
        except Exception:
            events = []
        next_event_id = (events[-1].get('id', 0) if events and isinstance(events[-1], dict) else 0) + 1
        comments.append({'user': display_name, 'text': 'left the live 👋', 'is_gift': False})
        events.append({'id': next_event_id, 'type': 'leave', 'user': display_name})
        session.comments_json = json.dumps(comments[-60:])
        session.events_json = json.dumps(events[-50:])
        update_fields.extend(['comments_json', 'events_json'])

        # If they were on stage / voice call, remove them automatically too
        if viewer_email:
            try:
                cohosts = json.loads(session.cohosts_json or '[]')
                if isinstance(cohosts, list):
                    filtered = [c for c in cohosts if (c.get('email') or '').lower() != viewer_email]
                    if len(filtered) != len(cohosts):
                        session.cohosts_json = json.dumps(filtered)
                        update_fields.append('cohosts_json')
                        if not filtered:
                            session.cohost_mode = 'none'
                            session.cohost_email = ''
                            session.cohost_name = ''
                            session.cohost_avatar = ''
                            update_fields.extend(['cohost_mode', 'cohost_email', 'cohost_name', 'cohost_avatar'])
            except Exception:
                pass

    session.save(update_fields=list(dict.fromkeys(update_fields)))
    return Response({'success': True, 'viewer_count': session.viewer_count})


@api_view(['POST'])
def live_stream_invite_view(request, stream_id):
    """Share/invite an online user who is NOT currently in the Live stream."""
    session = LiveStreamSession.objects.filter(id=stream_id, is_active=True).first()
    if not session:
        return Response({'success': False, 'error': 'Live stream is not active.'}, status=status.HTTP_404_NOT_FOUND)
    sender_email = (request.data.get('sender_email') or '').strip().lower()
    sender_name = (request.data.get('sender_name') or 'LocalFix User').strip()
    target_email = (request.data.get('target_email') or '').strip().lower()
    target_name = (request.data.get('target_name') or target_email.split('@')[0] or 'Friend').strip()
    if not target_email:
        return Response({'success': False, 'error': 'target_email is required.'}, status=status.HTTP_400_BAD_REQUEST)

    _push_notification(
        recipient_email=target_email,
        actor_email=sender_email or session.host_email,
        actor_name=sender_name,
        notif_type='live',
        title=f'🔴 {sender_name} invited you to LIVE!',
        body=f'Join "{session.title}" ({session.fixer_group}) with {session.host_name} right now!',
        ref_id=str(session.id),
    )

    # Also drop a direct chat message so they see the invite in Messenger too
    if sender_email and sender_email != target_email:
        try:
            ChatMessage.objects.create(
                sender_email=sender_email,
                recipient_email=target_email,
                text=f'🔴 Come join this LocalFix LIVE right now: "{session.title}" ({session.fixer_group}) with {session.host_name}!',
            )
        except Exception:
            pass

    session.shares_count += 1
    try:
        comments = json.loads(session.comments_json or '[]')
        if not isinstance(comments, list):
            comments = []
    except Exception:
        comments = []
    comments.append({'user': sender_name, 'text': f'invited {target_name} to join the LIVE! 🚀', 'is_gift': False})
    session.comments_json = json.dumps(comments[-60:])
    session.save(update_fields=['shares_count', 'comments_json'])
    return Response({'success': True, 'stream': _serialize_live_stream(session)})


@api_view(['POST'])
def live_stream_interact_view(request, stream_id):
    session = LiveStreamSession.objects.filter(id=stream_id, is_active=True).first()
    if not session:
        return Response({'success': False, 'error': 'Live stream has ended.'}, status=status.HTTP_404_NOT_FOUND)
    action = (request.data.get('action') or 'comment').strip().lower()
    user_name = (request.data.get('user_name') or 'Viewer').strip()
    text = (request.data.get('text') or '').strip()
    try:
        comments = json.loads(session.comments_json or '[]')
        if not isinstance(comments, list):
            comments = []
    except Exception:
        comments = []
    try:
        events = json.loads(session.events_json or '[]')
        if not isinstance(events, list):
            events = []
    except Exception:
        events = []

    next_event_id = (events[-1].get('id', 0) if events and isinstance(events[-1], dict) else 0) + 1

    if action == 'like':
        count = max(1, min(int(request.data.get('count') or 1), 20))
        session.likes_count += count
        events.append({
            'id': next_event_id,
            'type': 'like',
            'user': user_name,
            'count': count,
        })
        session.events_json = json.dumps(events[-50:])
        session.save(update_fields=['likes_count', 'events_json'])
    elif action == 'share':
        session.shares_count += 1
        comments.append({
            'user': user_name,
            'text': 'shared the LIVE stream! 🚀',
            'is_gift': False,
        })
        events.append({
            'id': next_event_id,
            'type': 'share',
            'user': user_name,
        })
        session.comments_json = json.dumps(comments[-60:])
        session.events_json = json.dumps(events[-50:])
        session.save(update_fields=['shares_count', 'comments_json', 'events_json'])
    elif action == 'gift':
        sender_email = (request.data.get('user_email') or request.data.get('sender_email') or request.headers.get('X-User-Email') or '').strip().lower()
        host_email = (session.host_email or '').strip().lower()
        if (sender_email and host_email and sender_email == host_email) or (
            not sender_email and user_name.strip().lower() == (session.host_name or '').strip().lower()
        ):
            return Response(
                {
                    'success': False,
                    'error': 'Streamers cannot send gifts to themselves.',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        gift_name = (request.data.get('gift_name') or 'Tape Measure').strip()
        gift_emoji = (request.data.get('gift_emoji') or '📏').strip()
        coins = max(10, int(request.data.get('coins') or 10))

        # Strictly require a valid sender profile with sufficient real wallet coins (ZERO free gifts!)
        sender_prof = UserProfile.objects.filter(email__iexact=sender_email).first() if sender_email else None
        if not sender_prof:
            return Response(
                {
                    'success': False,
                    'insufficient_coins': True,
                    'wallet_coins': 0,
                    'required_coins': coins,
                    'error': 'Please log in and buy LocalFix Coins to send Live Gifts.',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if (sender_prof.wallet_coins or 0) < coins:
            return Response(
                {
                    'success': False,
                    'insufficient_coins': True,
                    'wallet_coins': int(sender_prof.wallet_coins or 0),
                    'required_coins': coins,
                    'error': f'Not enough coins ({sender_prof.wallet_coins or 0} available, need {coins}). Tap Buy Coins to top up!',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        sender_prof.wallet_coins = max(0, (sender_prof.wallet_coins or 0) - coins)
        sender_prof.wallet_balance_usd = (Decimal(sender_prof.wallet_coins) * Decimal('0.01')).quantize(Decimal('0.01'))
        sender_prof.save(update_fields=['wallet_coins', 'wallet_balance_usd'])
        tier = (request.data.get('tier') or ('mega' if coins >= 10000 else ('epic' if coins >= 1000 else 'standard'))).strip()
        target = (request.data.get('target') or 'host').strip().lower()
        session.gift_coins += coins
        update_fields = ['gift_coins', 'comments_json', 'events_json']
        target_label = ''
        recipient_email = session.host_email
        try:
            cohosts = json.loads(session.cohosts_json or '[]')
            if not isinstance(cohosts, list):
                cohosts = []
        except Exception:
            cohosts = []

        if session.cohost_mode == 'battle' or (target and target != 'host'):
            if target == 'host':
                session.battle_host_points += coins
                update_fields.append('battle_host_points')
                target_label = f' to {session.host_name}'
                recipient_email = session.host_email
            elif target == 'guest':
                session.battle_guest_points += coins
                update_fields.append('battle_guest_points')
                if cohosts:
                    cohosts[0]['points'] = int(cohosts[0].get('points') or 0) + coins
                    session.cohosts_json = json.dumps(cohosts)
                    update_fields.append('cohosts_json')
                    recipient_email = cohosts[0].get('email') or session.cohost_email or session.host_email
                    target_label = f' to {cohosts[0].get("name") or session.cohost_name or "Challenger"}'
                else:
                    recipient_email = session.cohost_email or session.host_email
                    target_label = f' to {session.cohost_name or "Challenger"}'
            else:
                # 4-Player / Multi-Guest target by email
                matched_cohost = next((c for c in cohosts if (c.get('email') or '').lower() == target), None)
                if matched_cohost:
                    matched_cohost['points'] = int(matched_cohost.get('points') or 0) + coins
                    session.cohosts_json = json.dumps(cohosts)
                    update_fields.append('cohosts_json')
                    if cohosts and (cohosts[0].get('email') or '').lower() == target:
                        session.battle_guest_points = matched_cohost['points']
                        update_fields.append('battle_guest_points')
                    recipient_email = matched_cohost.get('email') or session.host_email
                    target_label = f' to {matched_cohost.get("name") or "Player"}'
                else:
                    session.battle_host_points += coins
                    update_fields.append('battle_host_points')
                    target_label = f' to {session.host_name}'

        # TikTok-style Live Gift Commission Split (Default: 70% Streamer / 30% LocalFix, configurable via GIFT_COMMISSION_PERCENT)
        try:
            gift_comm_pct = Decimal(os.environ.get('GIFT_COMMISSION_PERCENT', '30').strip())
            if gift_comm_pct < Decimal('0') or gift_comm_pct > Decimal('70'):
                gift_comm_pct = Decimal('30')
        except Exception:
            gift_comm_pct = Decimal('30')
        creator_share_ratio = (Decimal('100') - gift_comm_pct) / Decimal('100')
        creator_coins = max(1, int((Decimal(coins) * creator_share_ratio).quantize(Decimal('1'))))
        creator_usd = (Decimal(creator_coins) * Decimal('0.01')).quantize(Decimal('0.01'))

        if recipient_email:
            rec_profile = UserProfile.objects.filter(email__iexact=recipient_email).first()
            if rec_profile:
                rec_profile.wallet_coins = (rec_profile.wallet_coins or 0) + creator_coins
                rec_profile.wallet_balance_usd = (Decimal(rec_profile.wallet_coins) * Decimal('0.01')).quantize(Decimal('0.01'))
                rec_profile.save(update_fields=['wallet_coins', 'wallet_balance_usd'])
        comments.append({
            'user': user_name,
            'text': f'sent {gift_emoji} {gift_name} ({coins} coins){target_label}!',
            'is_gift': True,
        })
        events.append({
            'id': next_event_id,
            'type': 'gift',
            'user': user_name,
            'gift_name': gift_name,
            'gift_emoji': gift_emoji,
            'coins': coins,
            'tier': tier,
            'target': target,
        })
        session.comments_json = json.dumps(comments[-60:])
        session.events_json = json.dumps(events[-50:])
        session.save(update_fields=update_fields)
    elif text:
        comments.append({'user': user_name, 'text': text[:300], 'is_gift': False})
        session.comments_json = json.dumps(comments[-60:])
        session.save(update_fields=['comments_json'])

    return Response({'success': True, 'stream': _serialize_live_stream(session)})


@api_view(['POST'])
def live_stream_end_view(request, stream_id):
    session = LiveStreamSession.objects.filter(id=stream_id).first()
    if not session:
        return Response({'success': True})
    session.is_active = False
    session.ended_at = timezone.now()
    session.save(update_fields=['is_active', 'ended_at'])
    LiveViewerPeer.objects.filter(stream=session, is_active=True).update(is_active=False)
    return Response({'success': True})


# ---- 1-TO-MANY WEBRTC LIVE VIDEO BROADCAST SIGNALING ----

def _serialize_live_peer(peer):
    def _loads(raw, default):
        try:
            return json.loads(raw) if raw else default
        except Exception:
            return default
    return {
        'viewer_id': peer.viewer_id,
        'viewer_email': peer.viewer_email,
        'viewer_name': peer.viewer_name,
        'offer': _loads(peer.offer_sdp, None),
        'answer': _loads(peer.answer_sdp, None),
        'viewer_candidates': _loads(peer.viewer_candidates, []),
        'host_candidates': _loads(peer.host_candidates, []),
        'is_active': peer.is_active,
    }


@api_view(['POST'])
def live_webrtc_offer_view(request, stream_id):
    session = LiveStreamSession.objects.filter(id=stream_id, is_active=True).first()
    if not session:
        return Response({'success': False, 'error': 'Live stream not active.'}, status=status.HTTP_404_NOT_FOUND)
    viewer_id = (request.data.get('viewer_id') or '').strip()
    offer = request.data.get('offer')
    if not viewer_id or not offer:
        return Response({'success': False, 'error': 'viewer_id and offer are required.'}, status=status.HTTP_400_BAD_REQUEST)
    peer, _ = LiveViewerPeer.objects.update_or_create(
        stream=session,
        viewer_id=viewer_id,
        defaults={
            'viewer_email': (request.data.get('viewer_email') or '').strip().lower(),
            'viewer_name': (request.data.get('viewer_name') or 'Viewer').strip(),
            'offer_sdp': json.dumps(offer),
            'answer_sdp': '',
            'viewer_candidates': '[]',
            'host_candidates': '[]',
            'is_active': True,
        },
    )
    return Response({'success': True, 'peer': _serialize_live_peer(peer)})


@api_view(['GET'])
def live_webrtc_peers_view(request, stream_id):
    session = LiveStreamSession.objects.filter(id=stream_id).first()
    if not session:
        return Response({'success': False, 'peers': []}, status=status.HTTP_404_NOT_FOUND)
    peers = LiveViewerPeer.objects.filter(stream=session, is_active=True).order_by('created_at')
    return Response({'success': True, 'peers': [_serialize_live_peer(p) for p in peers]})


@api_view(['POST'])
def live_webrtc_answer_view(request, stream_id):
    viewer_id = (request.data.get('viewer_id') or '').strip()
    answer = request.data.get('answer')
    peer = LiveViewerPeer.objects.filter(stream_id=stream_id, viewer_id=viewer_id).first()
    if not peer or not answer:
        return Response({'success': False, 'error': 'Peer or answer missing.'}, status=status.HTTP_404_NOT_FOUND)
    peer.answer_sdp = json.dumps(answer)
    peer.save(update_fields=['answer_sdp', 'updated_at'])
    return Response({'success': True, 'peer': _serialize_live_peer(peer)})


@api_view(['POST'])
def live_webrtc_ice_view(request, stream_id):
    viewer_id = (request.data.get('viewer_id') or '').strip()
    role = (request.data.get('role') or 'viewer').strip().lower()
    candidate = request.data.get('candidate')
    peer = LiveViewerPeer.objects.filter(stream_id=stream_id, viewer_id=viewer_id).first()
    if not peer or not candidate:
        return Response({'success': False, 'error': 'Peer or candidate missing.'}, status=status.HTTP_404_NOT_FOUND)
    field = 'host_candidates' if role == 'host' else 'viewer_candidates'
    try:
        arr = json.loads(getattr(peer, field) or '[]')
        if not isinstance(arr, list):
            arr = []
    except Exception:
        arr = []
    arr.append(candidate)
    setattr(peer, field, json.dumps(arr[-60:]))
    peer.save(update_fields=[field, 'updated_at'])
    return Response({'success': True})


@api_view(['GET'])
def live_webrtc_peer_detail_view(request, stream_id, viewer_id):
    peer = LiveViewerPeer.objects.filter(stream_id=stream_id, viewer_id=viewer_id).first()
    if not peer:
        return Response({'success': False, 'error': 'Peer not found.'}, status=status.HTTP_404_NOT_FOUND)
    return Response({'success': True, 'peer': _serialize_live_peer(peer)})


# ---- LIVE STREAM GUEST TALK (NO BATTLE) & PK BATTLE REQUESTS ----

@api_view(['POST'])
def live_guest_request_view(request, stream_id):
    session = LiveStreamSession.objects.filter(id=stream_id, is_active=True).first()
    if not session:
        return Response({'success': False, 'error': 'Live stream not active.'}, status=status.HTTP_404_NOT_FOUND)
    email = (request.data.get('email') or '').strip().lower()
    name = (request.data.get('name') or email.split('@')[0] or 'Viewer').strip()
    avatar = (request.data.get('avatar') or '').strip()
    mode = (request.data.get('mode') or 'talk').strip().lower()
    if mode not in ('talk', 'battle', 'voice'):
        mode = 'talk'
    if not email:
        return Response({'success': False, 'error': 'email is required.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        reqs = json.loads(session.guest_requests_json or '[]')
        if not isinstance(reqs, list):
            reqs = []
    except Exception:
        reqs = []
    reqs = [r for r in reqs if (r.get('email') or '').lower() != email]
    reqs.append({
        'email': email,
        'name': name,
        'avatar': avatar,
        'mode': mode,
        'requested_at': timezone.now().isoformat(),
    })
    session.guest_requests_json = json.dumps(reqs[-20:])

    try:
        comments = json.loads(session.comments_json or '[]')
        if not isinstance(comments, list):
            comments = []
    except Exception:
        comments = []
    comments.append({
        'user': name,
        'text': 'requested to join PK Battle! ⚔️' if mode == 'battle' else 'requested to come up and talk! 🎙️',
        'is_gift': False,
    })
    session.comments_json = json.dumps(comments[-60:])
    session.save(update_fields=['guest_requests_json', 'comments_json'])
    return Response({'success': True, 'stream': _serialize_live_stream(session)})


@api_view(['POST'])
def live_guest_respond_view(request, stream_id):
    session = LiveStreamSession.objects.filter(id=stream_id, is_active=True).first()
    if not session:
        return Response({'success': False, 'error': 'Live stream not active.'}, status=status.HTTP_404_NOT_FOUND)
    action = (request.data.get('action') or 'accept').strip().lower()  # accept | decline | remove | invite | mute | start_battle | set_room_mode
    guest_email = (request.data.get('guest_email') or '').strip().lower()
    guest_name = (request.data.get('guest_name') or '').strip()
    guest_avatar = (request.data.get('guest_avatar') or '').strip()
    mode = (request.data.get('mode') or 'talk').strip().lower()
    if mode not in ('talk', 'battle', 'voice'):
        mode = 'talk'

    try:
        reqs = json.loads(session.guest_requests_json or '[]')
        if not isinstance(reqs, list):
            reqs = []
    except Exception:
        reqs = []
    try:
        comments = json.loads(session.comments_json or '[]')
        if not isinstance(comments, list):
            comments = []
    except Exception:
        comments = []
    try:
        cohosts = json.loads(session.cohosts_json or '[]')
        if not isinstance(cohosts, list):
            cohosts = []
    except Exception:
        cohosts = []

    if action == 'set_room_mode':
        new_room_mode = (request.data.get('room_mode') or 'video').strip().lower()
        if new_room_mode not in ('video', 'multiplayer', 'voice_stage'):
            new_room_mode = 'video'
        session.room_mode = new_room_mode
        label = (
            '🎙️ Switched to Voice Group Call Stage! Tap Request Mic to speak.'
            if new_room_mode == 'voice_stage'
            else ('🎮 Switched to 4-Player Live Arena!' if new_room_mode == 'multiplayer' else '📹 Switched to Video Live!')
        )
        comments.append({'user': 'LocalFix Live', 'text': label, 'is_gift': False})
        session.comments_json = json.dumps(comments[-60:])
        session.save(update_fields=['room_mode', 'comments_json'])
        return Response({'success': True, 'stream': _serialize_live_stream(session)})

    if action == 'mute':
        if not guest_email:
            return Response({'success': False, 'error': 'guest_email is required to mute.'}, status=status.HTTP_400_BAD_REQUEST)
        target_guest = next((c for c in cohosts if (c.get('email') or '').lower() == guest_email), None)
        if target_guest:
            if 'muted' in request.data:
                new_muted = bool(request.data.get('muted'))
            else:
                new_muted = not bool(target_guest.get('is_muted', False))
            target_guest['is_muted'] = new_muted
            session.cohosts_json = json.dumps(cohosts)
            comments.append({
                'user': 'LocalFix Live',
                'text': f'🔇 Host muted {target_guest.get("name") or "speaker"}.' if new_muted else f'🎙️ Host unmuted {target_guest.get("name") or "speaker"}.',
                'is_gift': False,
            })
            session.comments_json = json.dumps(comments[-60:])
            session.save(update_fields=['cohosts_json', 'comments_json'])
        return Response({'success': True, 'stream': _serialize_live_stream(session)})

    if action == 'start_battle':
        session.cohost_mode = 'battle'
        session.battle_host_points = 0
        session.battle_guest_points = 0
        for c in cohosts:
            c['points'] = 0
        session.cohosts_json = json.dumps(cohosts)
        session.battle_ends_at = timezone.now() + timedelta(minutes=3)
        player_count = 1 + len(cohosts)
        comments.append({
            'user': 'LocalFix Live',
            'text': f'⚔️ {player_count}-PLAYER LIVE BATTLE STARTED! Send gifts to boost your favorite player & earn wallet coins!',
            'is_gift': True,
        })
        session.comments_json = json.dumps(comments[-60:])
        session.save(update_fields=['cohost_mode', 'cohosts_json', 'battle_host_points', 'battle_guest_points', 'battle_ends_at', 'comments_json'])
        return Response({'success': True, 'stream': _serialize_live_stream(session)})

    if action == 'remove':
        if guest_email:
            removed = next((c for c in cohosts if (c.get('email') or '').lower() == guest_email), None)
            cohosts = [c for c in cohosts if (c.get('email') or '').lower() != guest_email]
            removed_name = (removed.get('name') if removed else '') or session.cohost_name or 'Guest'
            comments.append({
                'user': 'LocalFix Live',
                'text': f'{removed_name} left the stage.',
                'is_gift': False,
            })
        else:
            cohosts = []
            comments.append({
                'user': 'LocalFix Live',
                'text': 'Host ended the multi-player stage.',
                'is_gift': False,
            })
        session.cohosts_json = json.dumps(cohosts)
        if cohosts:
            session.cohost_email = cohosts[0].get('email', '')
            session.cohost_name = cohosts[0].get('name', '')
            session.cohost_avatar = cohosts[0].get('avatar', '')
            session.battle_guest_points = int(cohosts[0].get('points') or 0)
        else:
            session.cohost_mode = 'none'
            session.cohost_email = ''
            session.cohost_name = ''
            session.cohost_avatar = ''
            session.battle_host_points = 0
            session.battle_guest_points = 0
            session.battle_ends_at = None
        session.comments_json = json.dumps(comments[-60:])
        session.save(update_fields=[
            'cohost_mode', 'cohost_email', 'cohost_name', 'cohost_avatar', 'cohosts_json',
            'battle_host_points', 'battle_guest_points', 'battle_ends_at', 'comments_json',
        ])
        return Response({'success': True, 'stream': _serialize_live_stream(session)})

    if action == 'decline':
        reqs = [r for r in reqs if (r.get('email') or '').lower() != guest_email]
        session.guest_requests_json = json.dumps(reqs[-20:])
        session.save(update_fields=['guest_requests_json'])
        return Response({'success': True, 'stream': _serialize_live_stream(session)})

    # accept or invite: up to 3 guests (4 players total) in video/multiplayer, or up to 7 speakers in voice_stage!
    max_guests = 7 if session.room_mode == 'voice_stage' else 3
    matched = next((r for r in reqs if (r.get('email') or '').lower() == guest_email), None)
    if matched:
        guest_name = guest_name or matched.get('name') or guest_email.split('@')[0]
        guest_avatar = guest_avatar or matched.get('avatar') or ''
        mode = request.data.get('mode') or matched.get('mode') or mode
        reqs = [r for r in reqs if (r.get('email') or '').lower() != guest_email]
    elif guest_email:
        prof = UserProfile.objects.filter(email__iexact=guest_email).first()
        if prof:
            guest_name = guest_name or prof.name
            guest_avatar = guest_avatar or prof.avatar_url

    if guest_email:
        existing = next((c for c in cohosts if (c.get('email') or '').lower() == guest_email), None)
        if not existing:
            if len(cohosts) >= max_guests:
                return Response(
                    {'success': False, 'error': f'Stage is full (max {max_guests + 1} players/speakers).'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            cohosts.append({
                'email': guest_email,
                'name': guest_name or guest_email.split('@')[0] or 'Player',
                'avatar': guest_avatar,
                'points': 0,
                'is_muted': False,
                'seat_index': len(cohosts) + 1,
                'joined_at': timezone.now().isoformat(),
            })

    session.guest_requests_json = json.dumps(reqs[-20:])
    session.cohosts_json = json.dumps(cohosts)
    if len(cohosts) > 1 and session.room_mode == 'video':
        session.room_mode = 'multiplayer'
    session.cohost_mode = 'battle' if mode == 'battle' else ('talk' if cohosts else 'none')
    if cohosts:
        session.cohost_email = cohosts[0].get('email', '')
        session.cohost_name = cohosts[0].get('name', '')
        session.cohost_avatar = cohosts[0].get('avatar', '')

    if mode == 'battle':
        session.battle_host_points = 0
        session.battle_guest_points = 0
        for c in cohosts:
            c['points'] = 0
        session.cohosts_json = json.dumps(cohosts)
        session.battle_ends_at = timezone.now() + timedelta(minutes=3)
        comments.append({
            'user': 'LocalFix Live',
            'text': f'⚔️ {1 + len(cohosts)}-PLAYER PK BATTLE: {session.host_name} + {len(cohosts)} challenger(s)! Send gifts to win coins!',
            'is_gift': True,
        })
    else:
        comments.append({
            'user': 'LocalFix Live',
            'text': f'🎙️ {guest_name or "Guest"} came up on stage ({1 + len(cohosts)}/{max_guests + 1})!',
            'is_gift': False,
        })
    session.comments_json = json.dumps(comments[-60:])
    session.save(update_fields=[
        'guest_requests_json', 'room_mode', 'cohost_mode', 'cohost_email', 'cohost_name', 'cohost_avatar',
        'cohosts_json', 'battle_host_points', 'battle_guest_points', 'battle_ends_at', 'comments_json',
    ])
    return Response({'success': True, 'stream': _serialize_live_stream(session)})


# ---- LIVE GAME WINNINGS & GIFT COINS WALLET + WITHDRAWAL REQUESTS ----

@api_view(['GET'])
def wallet_summary_view(request):
    email = (request.query_params.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    if not email:
        return Response({'success': False, 'error': 'email is required.'}, status=status.HTTP_400_BAD_REQUEST)
    profile = UserProfile.objects.filter(email__iexact=email).first()
    coins = int(profile.wallet_coins or 0) if profile else 0
    balance_usd = float(profile.wallet_balance_usd or Decimal('0.00')) if profile else 0.0
    withdrawals = WithdrawalRequest.objects.filter(user_email__iexact=email)[:20]
    return Response({
        'success': True,
        'wallet_coins': coins,
        'wallet_balance_usd': round(balance_usd, 2),
        'coin_rate_usd': 0.01,
        'min_withdraw_coins': 500,
        'min_withdraw_usd': 5.00,
        'withdrawals': [
            {
                'id': w.id,
                'amount_coins': w.amount_coins,
                'amount_usd': float(w.amount_usd),
                'payout_method': w.payout_method,
                'bank_name': w.bank_name,
                'account_number': w.account_number,
                'account_name': w.account_name,
                'status': w.status,
                'created_at': w.created_at.isoformat(),
            }
            for w in withdrawals
        ],
    })


@api_view(['POST'])
def wallet_withdraw_view(request):
    email = (request.data.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    if not email:
        return Response({'success': False, 'error': 'email is required.'}, status=status.HTTP_400_BAD_REQUEST)
    profile = UserProfile.objects.filter(email__iexact=email).first()
    if not profile:
        return Response({'success': False, 'error': 'Account not found.'}, status=status.HTTP_404_NOT_FOUND)
    try:
        amount_coins = int(request.data.get('amount_coins') or 0)
    except (TypeError, ValueError):
        amount_coins = 0
    if amount_coins < 500:
        return Response({'success': False, 'error': 'Minimum withdrawal is 500 coins ($5.00).'}, status=status.HTTP_400_BAD_REQUEST)
    if (profile.wallet_coins or 0) < amount_coins:
        return Response({'success': False, 'error': 'Insufficient coin balance.'}, status=status.HTTP_400_BAD_REQUEST)

    payout_method = (request.data.get('payout_method') or 'bank_transfer').strip().lower()
    bank_name = (request.data.get('bank_name') or '').strip()[:120]
    bank_code = (request.data.get('bank_code') or '').strip()[:32]
    account_number = (request.data.get('account_number') or '').strip()[:80]
    account_name = (request.data.get('account_name') or profile.name or '').strip()[:120]
    pin = (request.data.get('pin') or '').strip()
    if len(pin) != 4 or not pin.isdigit():
        return Response({'success': False, 'error': 'Please enter a valid 4-digit Withdrawal PIN.'}, status=status.HTTP_400_BAD_REQUEST)
    if profile.withdrawal_pin_hash:
        if not check_password(pin, profile.withdrawal_pin_hash):
            return Response({'success': False, 'error': 'Incorrect 4-digit Withdrawal PIN.'}, status=status.HTTP_403_FORBIDDEN)
    else:
        profile.withdrawal_pin_hash = make_password(pin)
    if not bank_name or not account_number:
        return Response({'success': False, 'error': 'Please provide your bank/wallet name and account number.'}, status=status.HTTP_400_BAD_REQUEST)

    amount_usd = (Decimal(amount_coins) * Decimal('0.01')).quantize(Decimal('0.01'))
    profile.wallet_coins = max(0, (profile.wallet_coins or 0) - amount_coins)
    profile.wallet_balance_usd = max(Decimal('0.00'), (profile.wallet_balance_usd or Decimal('0.00')) - amount_usd)
    profile.save(update_fields=['wallet_coins', 'wallet_balance_usd', 'withdrawal_pin_hash'])

    req_obj = WithdrawalRequest.objects.create(
        user_email=email,
        user_name=profile.name or email.split('@')[0],
        amount_coins=amount_coins,
        amount_usd=amount_usd,
        payout_method=payout_method,
        bank_name=bank_name,
        bank_code=bank_code,
        account_number=account_number,
        account_name=account_name,
        status='pending',
    )
    _push_notification(
        recipient_email=email,
        actor_email='wallet@localfix.com',
        actor_name='LocalFix Wallet',
        notif_type='general',
        title=f'💸 Withdrawal Requested: ${float(amount_usd):.2f}',
        body=f'Your payout of {amount_coins} coins (${float(amount_usd):.2f}) to {bank_name} ({account_number}) is queued for settlement.',
        ref_id=str(req_obj.id),
    )
    return Response({
        'success': True,
        'withdrawal_id': req_obj.id,
        'amount_coins': amount_coins,
        'amount_usd': float(amount_usd),
        'remaining_coins': profile.wallet_coins,
        'remaining_balance_usd': float(profile.wallet_balance_usd),
        'status': req_obj.status,
    }, status=status.HTTP_201_CREATED)


# ---- COIN TOP-UP ("BUY COINS"), PAYSTACK BANKS, ACCOUNT RESOLVE & SIGNED WEBHOOK ----

COIN_PACKS = {
    100: Decimal('1.00'),
    300: Decimal('3.00'),
    500: Decimal('5.00'),
    1000: Decimal('10.00'),
    1500: Decimal('15.00'),
    5000: Decimal('50.00'),
    15000: Decimal('150.00'),
}

DEFAULT_BANKS = [
    {'name': 'GTBank', 'code': '058'},
    {'name': 'Access Bank', 'code': '044'},
    {'name': 'Zenith Bank', 'code': '057'},
    {'name': 'UBA', 'code': '033'},
    {'name': 'First Bank of Nigeria', 'code': '011'},
    {'name': 'OPay', 'code': '999992'},
    {'name': 'PalmPay', 'code': '999991'},
    {'name': 'Kuda Bank', 'code': '50211'},
    {'name': 'Moniepoint MFB', 'code': '50515'},
    {'name': 'Fidelity Bank', 'code': '070'},
    {'name': 'Stanbic IBTC', 'code': '221'},
    {'name': 'Sterling Bank', 'code': '232'},
]


def _credit_coin_topup(topup):
    if topup.status == 'paid':
        return
    topup.status = 'paid'
    topup.paid_at = timezone.now()
    topup.save(update_fields=['status', 'paid_at'])
    prof = UserProfile.objects.filter(email__iexact=topup.user_email).first()
    if prof:
        prof.wallet_coins = (prof.wallet_coins or 0) + topup.coins
        prof.wallet_balance_usd = (Decimal(prof.wallet_coins) * Decimal('0.01')).quantize(Decimal('0.01'))
        prof.save(update_fields=['wallet_coins', 'wallet_balance_usd'])
    _push_notification(
        recipient_email=topup.user_email,
        actor_email='wallet@localfix.com',
        actor_name='LocalFix Wallet',
        notif_type='general',
        title=f'🪙 +{topup.coins} Coins Credited!',
        body=f'Your purchase of {topup.coins} LocalFix Coins is complete. Enjoy gifting & 4-Player PK battles!',
        ref_id=topup.reference,
    )


@api_view(['POST'])
def wallet_topup_init_view(request):
    email = (request.data.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    if not email:
        return Response({'success': False, 'error': 'email is required.'}, status=status.HTTP_400_BAD_REQUEST)
    try:
        coins = int(request.data.get('coins') or 500)
    except (TypeError, ValueError):
        coins = 500
    amount_usd = COIN_PACKS.get(coins, (Decimal(coins) * Decimal('0.012')).quantize(Decimal('0.01')))
    ref = f'LF-COIN-{secrets.token_hex(6).upper()}'
    topup = CoinTopUp.objects.create(
        user_email=email,
        coins=coins,
        amount_usd=amount_usd,
        provider='paystack',
        reference=ref,
        status='pending',
    )

    paystack_key = os.environ.get('PAYSTACK_SECRET_KEY', '').strip()
    req_currency = (request.data.get('currency') or 'NGN').strip().upper()
    currency_rates = {
        'USD': Decimal('1'),
        'NGN': Decimal(os.environ.get('USD_TO_NGN_RATE', '1550')),
        'GHS': Decimal('15.5'),
        'KES': Decimal('130'),
        'ZAR': Decimal('18.5'),
        'XOF': Decimal('605'),
        'GBP': Decimal('0.79'),
        'EUR': Decimal('0.92'),
        'CAD': Decimal('1.38'),
        'AUD': Decimal('1.53'),
        'AED': Decimal('3.67'),
        'INR': Decimal('84'),
        'UGX': Decimal('3700'),
        'TZS': Decimal('2650'),
        'RWF': Decimal('1350'),
        'EGP': Decimal('49'),
        'BRL': Decimal('5.7'),
    }
    try:
        custom_local = request.data.get('amount_local')
        local_amount = Decimal(str(custom_local)).quantize(Decimal('0.01')) if custom_local else (
            amount_usd * currency_rates.get(req_currency, Decimal('1'))
        ).quantize(Decimal('0.01'))
    except Exception:
        local_amount = (amount_usd * currency_rates.get(req_currency, Decimal('1'))).quantize(Decimal('0.01'))

    # Paystack natively settles in NGN, GHS, ZAR, KES, USD, XOF
    paystack_supported = {'NGN', 'GHS', 'ZAR', 'KES', 'USD', 'XOF'}
    charge_currency = req_currency if req_currency in paystack_supported else 'USD'
    charge_amount = local_amount if charge_currency == req_currency else amount_usd

    if paystack_key:
        def _call_paystack_init(curr, amt_decimal):
            amount_minor = int((amt_decimal * 100).quantize(Decimal('1')))
            payload = json.dumps({
                'email': email,
                'amount': amount_minor,
                'currency': curr,
                'reference': ref,
                'metadata': {
                    'type': 'coin_topup',
                    'coins': coins,
                    'email': email,
                    'display_currency': req_currency,
                    'display_amount': float(local_amount),
                },
            }).encode('utf-8')
            req = urllib.request.Request(
                'https://api.paystack.co/transaction/initialize',
                data=payload,
                headers={
                    'Authorization': f'Bearer {paystack_key}',
                    'Content-Type': 'application/json',
                    'Accept': 'application/json',
                    'User-Agent': 'LocalFix-Backend/1.0 (https://localfix.app)',
                },
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode('utf-8'))

        try:
            try:
                pdata = _call_paystack_init(charge_currency, charge_amount)
            except urllib.error.HTTPError as http_err:
                err_body = http_err.read().decode('utf-8', errors='ignore')
                # If merchant Paystack account only supports NGN, automatically retry in NGN!
                if charge_currency != 'NGN' and http_err.code in (400, 403):
                    ngn_amt = (amount_usd * currency_rates['NGN']).quantize(Decimal('0.01'))
                    charge_currency = 'NGN'
                    charge_amount = ngn_amt
                    pdata = _call_paystack_init('NGN', ngn_amt)
                else:
                    return Response(
                        {'success': False, 'error': f'Paystack HTTP {http_err.code}: {err_body[:220]}'},
                        status=status.HTTP_502_BAD_GATEWAY,
                    )
            if pdata.get('status') and pdata.get('data', {}).get('authorization_url'):
                return Response({
                    'success': True,
                    'reference': ref,
                    'coins': coins,
                    'amount_usd': float(amount_usd),
                    'currency': req_currency,
                    'amount_local': float(local_amount),
                    'charge_currency': charge_currency,
                    'checkout_url': pdata['data']['authorization_url'],
                    'provider': 'paystack',
                }, status=status.HTTP_201_CREATED)
            return Response(
                {'success': False, 'error': pdata.get('message') or 'Paystack did not return a checkout URL.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except Exception as exc:
            return Response({'success': False, 'error': f'Paystack init error: {exc}'}, status=status.HTTP_502_BAD_GATEWAY)

    return Response({
        'success': True,
        'reference': topup.reference,
        'coins': coins,
        'amount_usd': float(amount_usd),
        'currency': req_currency,
        'amount_local': float(local_amount),
        'charge_currency': charge_currency,
        'checkout_url': '',
        'paystack_configured': False,
        'message': f'Top-up initialized for {req_currency} {local_amount}. Add PAYSTACK_SECRET_KEY in Render Environment Variables to enable live checkout.',
    }, status=status.HTTP_201_CREATED)


@api_view(['POST'])
def wallet_topup_verify_view(request):
    ref = (request.data.get('reference') or '').strip()
    if not ref:
        return Response({'success': False, 'error': 'reference is required.'}, status=status.HTTP_400_BAD_REQUEST)
    topup = CoinTopUp.objects.filter(reference=ref).first()
    if not topup:
        return Response({'success': False, 'error': 'Top-up reference not found.'}, status=status.HTTP_404_NOT_FOUND)
    if topup.status == 'paid':
        prof = UserProfile.objects.filter(email__iexact=topup.user_email).first()
        return Response({'success': True, 'status': 'paid', 'wallet_coins': int(prof.wallet_coins or 0) if prof else topup.coins})

    paystack_key = os.environ.get('PAYSTACK_SECRET_KEY', '').strip()
    if not paystack_key:
        return Response({'success': False, 'error': 'PAYSTACK_SECRET_KEY not configured on server yet.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        req = urllib.request.Request(
            f'https://api.paystack.co/transaction/verify/{urllib.parse.quote(ref)}',
            headers={'Authorization': f'Bearer {paystack_key}', 'Accept': 'application/json', 'User-Agent': 'LocalFix-Backend/1.0 (https://localfix.app)'},
            method='GET',
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            pdata = json.loads(resp.read().decode('utf-8'))
        if pdata.get('status') and pdata.get('data', {}).get('status') == 'success':
            _credit_coin_topup(topup)
            prof = UserProfile.objects.filter(email__iexact=topup.user_email).first()
            return Response({
                'success': True,
                'status': 'paid',
                'coins_added': topup.coins,
                'wallet_coins': int(prof.wallet_coins or 0) if prof else topup.coins,
            })
        return Response({'success': False, 'error': 'Payment not completed yet on Paystack.'}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as exc:
        return Response({'success': False, 'error': f'Verification error: {exc}'}, status=status.HTTP_502_BAD_GATEWAY)


@api_view(['GET'])
def paystack_banks_view(request):
    paystack_key = os.environ.get('PAYSTACK_SECRET_KEY', '').strip()
    if paystack_key:
        try:
            req = urllib.request.Request(
                'https://api.paystack.co/bank?country=nigeria&perPage=100',
                headers={'Authorization': f'Bearer {paystack_key}', 'Accept': 'application/json', 'User-Agent': 'LocalFix-Backend/1.0 (https://localfix.app)'},
                method='GET',
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                pdata = json.loads(resp.read().decode('utf-8'))
            if pdata.get('status') and isinstance(pdata.get('data'), list):
                banks = [{'name': b.get('name', ''), 'code': b.get('code', '')} for b in pdata['data'] if b.get('name') and b.get('code')]
                return Response({'success': True, 'banks': banks, 'source': 'paystack'})
        except Exception:
            pass
    return Response({'success': True, 'banks': DEFAULT_BANKS, 'source': 'default'})


@api_view(['POST'])
def paystack_resolve_account_view(request):
    account_number = (request.data.get('account_number') or '').strip()
    bank_code = (request.data.get('bank_code') or '').strip()
    if len(account_number) < 10 or not bank_code:
        return Response({'success': False, 'error': 'Enter a 10-digit account number and select a bank.'}, status=status.HTTP_400_BAD_REQUEST)

    paystack_key = os.environ.get('PAYSTACK_SECRET_KEY', '').strip()
    if not paystack_key:
        return Response({
            'success': False,
            'paystack_configured': False,
            'error': 'Auto account-name lookup activates as soon as PAYSTACK_SECRET_KEY is added on Render. You can still type your account name manually.',
        }, status=status.HTTP_400_BAD_REQUEST)

    try:
        url = f'https://api.paystack.co/bank/resolve?account_number={urllib.parse.quote(account_number)}&bank_code={urllib.parse.quote(bank_code)}'
        req = urllib.request.Request(url, headers={'Authorization': f'Bearer {paystack_key}', 'Accept': 'application/json', 'User-Agent': 'LocalFix-Backend/1.0 (https://localfix.app)'}, method='GET')
        with urllib.request.urlopen(req, timeout=12) as resp:
            pdata = json.loads(resp.read().decode('utf-8'))
        if pdata.get('status') and pdata.get('data', {}).get('account_name'):
            return Response({
                'success': True,
                'account_name': pdata['data']['account_name'],
                'account_number': pdata['data'].get('account_number', account_number),
            })
        return Response({'success': False, 'error': pdata.get('message') or 'Could not resolve account name.'}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as exc:
        return Response({'success': False, 'error': f'Account lookup failed: {exc}'}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
def paystack_webhook_view(request):
    """Real HMAC-SHA512 signed Paystack Webhook for automatic Coin Top-Ups, Verification Badges & Escrow funding."""
    paystack_key = os.environ.get('PAYSTACK_SECRET_KEY', '').strip()
    signature = (request.headers.get('X-Paystack-Signature') or '').strip()
    raw_body = request.body or b''
    if paystack_key:
        expected = hmac.new(paystack_key.encode('utf-8'), raw_body, hashlib.sha512).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return Response({'success': False, 'error': 'Invalid Paystack signature.'}, status=status.HTTP_401_UNAUTHORIZED)

    event = (request.data.get('event') or '').strip()
    data = request.data.get('data') or {}
    ref = (data.get('reference') or '').strip()
    if event == 'charge.success' and ref:
        # 1. Coin Top-Up
        topup = CoinTopUp.objects.filter(reference=ref).first()
        if topup:
            _credit_coin_topup(topup)
        # 2. Verification Badge Subscription (only for weekly/monthly/yearly plans, not escrow!)
        tx = PaymentTransaction.objects.filter(reference=ref).first()
        if tx and tx.status != 'paid':
            tx.status = 'paid'
            tx.verified_at = timezone.now()
            tx.save(update_fields=['status', 'verified_at'])
            if tx.plan in ('weekly', 'monthly', 'yearly'):
                days = 365 if tx.plan == 'yearly' else (30 if tx.plan == 'monthly' else 7)
                prof = UserProfile.objects.filter(email__iexact=tx.user_email).first()
                if prof:
                    prof.verified_plan = tx.plan
                    prof.verified_until = timezone.now() + timedelta(days=days)
                    prof.save(update_fields=['verified_plan', 'verified_until'])
        # 3. Escrow Booking Funding (Paystack verified!)
        booking = ServiceBooking.objects.filter(
            Q(paystack_reference=ref) | Q(booking_code=ref)
        ).first()
        if booking and not booking.escrow_paid:
            _mark_booking_escrow_paid(booking, ref)

    return Response({'received': True})


# ---- TRACKED SERVICE BOOKINGS & 5-STAR ARTISAN REVIEWS ----

def _get_platform_fee_percent():
    try:
        val = Decimal(os.environ.get('PLATFORM_FEE_PERCENT', '5.0').strip())
        if Decimal('0') <= val <= Decimal('50'):
            return val
    except Exception:
        pass
    return Decimal('5.0')


def _serialize_booking(b):
    fee_pct = _get_platform_fee_percent()
    budget = Decimal(b.budget_usd or 0)
    fee_usd = (budget * fee_pct / Decimal('100')).quantize(Decimal('0.01'))
    net_usd = (budget - fee_usd).quantize(Decimal('0.01'))
    return {
        'id': b.id,
        'booking_code': b.booking_code,
        'customer_email': b.customer_email,
        'customer_name': b.customer_name,
        'artisan_email': b.artisan_email,
        'artisan_name': b.artisan_name,
        'artisan_trade': b.artisan_trade,
        'service_description': b.service_description,
        'location': b.location,
        'schedule_slot': b.schedule_slot,
        'budget_usd': float(budget),
        'platform_fee_percent': float(fee_pct),
        'platform_fee_usd': float(fee_usd),
        'artisan_payout_usd': float(net_usd),
        'client_agreed': bool(b.client_agreed),
        'artisan_agreed': bool(b.artisan_agreed),
        'negotiation_note': b.negotiation_note or '',
        'status': b.status,
        'escrow_paid': bool(b.escrow_paid),
        'paystack_reference': b.paystack_reference or '',
        'paid_currency': b.paid_currency or 'USD',
        'paid_amount_local': float(b.paid_amount_local or 0),
        'paid_at': b.paid_at.isoformat() if b.paid_at else None,
        'receipt_available': bool(b.escrow_paid and b.status in ('escrow_funded', 'completed')),
        'rating': b.rating,
        'review_text': b.review_text,
        'created_at': b.created_at.isoformat(),
    }


def _mark_booking_escrow_paid(booking: ServiceBooking, reference: str):
    """Marks a ServiceBooking as Paystack-paid & Escrow-funded, unlocking PDF receipts."""
    if booking.escrow_paid and booking.status in ('escrow_funded', 'completed'):
        return booking
    booking.escrow_paid = True
    booking.paystack_reference = reference or booking.paystack_reference
    booking.paid_at = booking.paid_at or timezone.now()
    booking.client_agreed = True
    booking.artisan_agreed = True
    if booking.status in ('requested', 'accepted'):
        booking.status = 'escrow_funded'
    booking.save(
        update_fields=[
            'escrow_paid',
            'paystack_reference',
            'paid_at',
            'client_agreed',
            'artisan_agreed',
            'status',
        ]
    )
    tx = PaymentTransaction.objects.filter(reference=booking.paystack_reference).first()
    if tx and tx.status != 'paid':
        tx.status = 'paid'
        tx.verified_at = timezone.now()
        tx.save(update_fields=['status', 'verified_at'])
    _push_notification(
        recipient_email=booking.artisan_email,
        actor_email=booking.customer_email,
        actor_name=booking.customer_name,
        notif_type='booking',
        title=f'🔐 Escrow Funded via Paystack ({booking.booking_code})',
        body=f'{booking.customer_name} locked ${float(booking.budget_usd):.2f} safely in LocalFix Escrow (Ref: {booking.paystack_reference}). You can start work now!',
        ref_id=booking.booking_code,
    )
    return booking


_BOOKING_CURRENCY_RATES = {
    'USD': Decimal('1'),
    'NGN': Decimal(os.environ.get('USD_TO_NGN_RATE', '1480')),
    'GHS': Decimal('15.5'),
    'KES': Decimal('130'),
    'ZAR': Decimal('18.5'),
    'XOF': Decimal('605'),
    'GBP': Decimal('0.79'),
    'EUR': Decimal('0.92'),
    'CAD': Decimal('1.36'),
    'AUD': Decimal('1.53'),
    'AED': Decimal('3.67'),
    'INR': Decimal('84'),
    'UGX': Decimal('3700'),
    'TZS': Decimal('2650'),
    'RWF': Decimal('1350'),
    'EGP': Decimal('49'),
    'BRL': Decimal('5.7'),
}


@api_view(['GET', 'POST'])
def bookings_list_create_view(request):
    if request.method == 'GET':
        email = (request.query_params.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
        qs = ServiceBooking.objects.all()
        if email:
            qs = qs.filter(Q(customer_email__iexact=email) | Q(artisan_email__iexact=email))
        items = [_serialize_booking(b) for b in qs[:50]]
        return Response({'success': True, 'count': len(items), 'bookings': items})

    customer_email = (request.data.get('customer_email') or request.headers.get('X-User-Email') or '').strip().lower()
    customer_name = (request.data.get('customer_name') or 'Customer').strip()
    artisan_email = (request.data.get('artisan_email') or '').strip().lower()
    artisan_name = (request.data.get('artisan_name') or 'Artisan').strip()
    artisan_trade = (request.data.get('artisan_trade') or 'Verified Fixer').strip()
    desc = (request.data.get('service_description') or '').strip()
    location = (request.data.get('location') or 'Global').strip()
    schedule_slot = (request.data.get('schedule_slot') or 'Today (Express)').strip()
    req_currency = (request.data.get('currency') or 'USD').strip().upper()
    rate = _BOOKING_CURRENCY_RATES.get(req_currency, Decimal('1'))

    amount_local = Decimal('0.00')
    try:
        if request.data.get('amount_local') not in (None, ''):
            amount_local = Decimal(str(request.data.get('amount_local'))).quantize(Decimal('0.01'))
    except Exception:
        amount_local = Decimal('0.00')

    try:
        if amount_local > 0:
            budget_usd = (amount_local / rate).quantize(Decimal('0.01'))
        else:
            budget_usd = Decimal(str(request.data.get('budget_usd') or '0')).quantize(Decimal('0.01'))
            amount_local = (budget_usd * rate).quantize(Decimal('0.01'))
    except Exception:
        budget_usd = Decimal('0.00')

    if not customer_email or not artisan_email or not desc:
        return Response({'success': False, 'error': 'customer_email, artisan_email, and service_description are required.'}, status=status.HTTP_400_BAD_REQUEST)

    code = f'LF-BK-{secrets.token_hex(3).upper()}'
    booking = ServiceBooking.objects.create(
        booking_code=code,
        customer_email=customer_email,
        customer_name=customer_name,
        artisan_email=artisan_email,
        artisan_name=artisan_name,
        artisan_trade=artisan_trade,
        service_description=desc,
        location=location,
        schedule_slot=schedule_slot,
        budget_usd=budget_usd,
        paid_currency=req_currency,
        paid_amount_local=amount_local,
        status='requested',
    )
    _push_notification(
        recipient_email=artisan_email,
        actor_email=customer_email,
        actor_name=customer_name,
        notif_type='booking',
        title=f'📅 New Booking Request ({code})',
        body=f'{customer_name} booked you for "{desc[:80]}" ({schedule_slot}, {req_currency} {float(amount_local):,.2f}).',
        ref_id=code,
    )
    return Response({'success': True, 'booking': _serialize_booking(booking)}, status=status.HTTP_201_CREATED)


@api_view(['POST'])
def booking_action_view(request, booking_id):
    booking = ServiceBooking.objects.filter(id=booking_id).first()
    if not booking:
        return Response({'success': False, 'error': 'Booking not found.'}, status=status.HTTP_404_NOT_FOUND)
    action = (request.data.get('action') or '').strip().lower()
    actor_email = (request.data.get('actor_email') or request.headers.get('X-User-Email') or '').strip().lower()
    if action == 'accept':
        booking.status = 'accepted'
        booking.artisan_agreed = True
        booking.save(update_fields=['status', 'artisan_agreed'])
    elif action == 'negotiate':
        if booking.status in ('completed', 'cancelled'):
            return Response({'success': False, 'error': 'Cannot negotiate a completed or cancelled booking.'}, status=status.HTTP_400_BAD_REQUEST)
        req_curr = (request.data.get('currency') or booking.paid_currency or 'USD').strip().upper()
        rate = _BOOKING_CURRENCY_RATES.get(req_curr, Decimal('1'))
        new_local = Decimal('0.00')
        try:
            if request.data.get('proposed_amount_local') not in (None, ''):
                new_local = Decimal(str(request.data.get('proposed_amount_local'))).quantize(Decimal('0.01'))
                new_budget = (new_local / rate).quantize(Decimal('0.01'))
            else:
                new_budget = Decimal(str(request.data.get('proposed_budget_usd') or '0')).quantize(Decimal('0.01'))
                new_local = (new_budget * rate).quantize(Decimal('0.01'))
        except Exception:
            return Response({'success': False, 'error': 'Invalid proposed price.'}, status=status.HTTP_400_BAD_REQUEST)
        if new_local <= 0 and new_budget <= 0:
            return Response({'success': False, 'error': 'Proposed price must be greater than 0.'}, status=status.HTTP_400_BAD_REQUEST)
        note = (request.data.get('note') or '').strip()[:240]
        is_artisan_actor = actor_email and actor_email == (booking.artisan_email or '').lower()
        booking.budget_usd = new_budget
        booking.paid_currency = req_curr
        booking.paid_amount_local = new_local
        booking.negotiation_note = note or f'Counter-offer: {req_curr} {float(new_local):,.2f}'
        booking.artisan_agreed = bool(is_artisan_actor)
        booking.client_agreed = not bool(is_artisan_actor)
        if booking.status == 'accepted':
            booking.status = 'requested'
        booking.save(update_fields=['budget_usd', 'paid_currency', 'paid_amount_local', 'negotiation_note', 'artisan_agreed', 'client_agreed', 'status'])
        recipient = booking.customer_email if is_artisan_actor else booking.artisan_email
        sender_name = booking.artisan_name if is_artisan_actor else booking.customer_name
        _push_notification(
            recipient_email=recipient,
            actor_email=actor_email,
            actor_name=sender_name,
            notif_type='booking',
            title=f'💬 Price Counter-Offer ({booking.booking_code})',
            body=f'{sender_name} proposed {req_curr} {float(new_local):,.2f}. Open Escrow Vault to agree or counter-offer.',
            ref_id=booking.booking_code,
        )
    elif action == 'agree':
        is_artisan_actor = actor_email and actor_email == (booking.artisan_email or '').lower()
        if is_artisan_actor:
            booking.artisan_agreed = True
        else:
            booking.client_agreed = True
        if booking.client_agreed and booking.artisan_agreed and booking.status == 'requested':
            booking.status = 'accepted'
        booking.save(update_fields=['client_agreed', 'artisan_agreed', 'status'])
    elif action == 'fund_escrow':
        # Real Paystack payment is strictly required before Escrow can be funded!
        if not booking.escrow_paid:
            return Response(
                {
                    'success': False,
                    'requires_payment': True,
                    'error': 'Payment required: please complete Paystack Checkout to fund Escrow and unlock your official PDF receipt.',
                },
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )
        booking.status = 'escrow_funded'
        booking.client_agreed = True
        booking.artisan_agreed = True
        booking.save(update_fields=['status', 'client_agreed', 'artisan_agreed'])
    elif action == 'complete':
        if actor_email and booking.customer_email and actor_email != booking.customer_email.lower():
            return Response({'success': False, 'error': 'Only the Client can mark the job complete and release Escrow funds.'}, status=status.HTTP_403_FORBIDDEN)
        if not booking.escrow_paid or booking.status != 'escrow_funded':
            return Response(
                {
                    'success': False,
                    'requires_payment': True,
                    'error': 'Cannot release funds: Escrow has not been funded via Paystack yet. Complete Paystack Escrow payment first.',
                },
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )
        was_completed = (booking.status == 'completed')
        booking.status = 'completed'
        booking.save(update_fields=['status'])
        if not was_completed and booking.artisan_email and Decimal(booking.budget_usd or 0) > 0:
            fee_pct = _get_platform_fee_percent()
            budget = Decimal(booking.budget_usd or 0)
            fee_usd = (budget * fee_pct / Decimal('100')).quantize(Decimal('0.01'))
            net_usd = (budget - fee_usd).quantize(Decimal('0.01'))
            net_coins = int((net_usd * Decimal('100')).quantize(Decimal('1')))
            # Record LocalFix's 5% platform fee revenue in PaymentTransaction for Admin accounting
            PaymentTransaction.objects.get_or_create(
                reference=f'FEE-{booking.booking_code}',
                defaults={
                    'user_email': booking.customer_email,
                    'plan': 'escrow_fee_5pct',
                    'provider': 'paystack',
                    'amount_minor': int((fee_usd * 100).quantize(Decimal('1'))),
                    'currency': 'USD',
                    'status': 'paid',
                    'verified_at': timezone.now(),
                },
            )
            artisan_prof = UserProfile.objects.filter(email__iexact=booking.artisan_email).first()
            if artisan_prof and net_coins > 0:
                artisan_prof.wallet_coins = int(artisan_prof.wallet_coins or 0) + net_coins
                artisan_prof.wallet_balance_usd = (
                    Decimal(str(artisan_prof.wallet_balance_usd or 0)) + net_usd
                ).quantize(Decimal('0.01'))
                artisan_prof.save(update_fields=['wallet_coins', 'wallet_balance_usd'])
                _push_notification(
                    recipient_email=booking.artisan_email,
                    actor_email=booking.customer_email,
                    actor_name=booking.customer_name,
                    notif_type='booking',
                    title=f'💰 Escrow Released ({booking.booking_code})',
                    body=f'Job ${float(budget):.2f} minus {float(fee_pct):.1f}% LocalFix fee (${float(fee_usd):.2f}) = ${float(net_usd):.2f} credited to your Wallet!',
                    ref_id=booking.booking_code,
                )
    elif action == 'cancel':
        booking.status = 'cancelled'
        booking.save(update_fields=['status'])
    elif action == 'review':
        try:
            rating = max(1, min(5, int(request.data.get('rating') or 5)))
        except (TypeError, ValueError):
            rating = 5
        booking.rating = rating
        booking.review_text = (request.data.get('review_text') or '').strip()[:400]
        booking.save(update_fields=['rating', 'review_text'])
    else:
        return Response({'success': False, 'error': 'Invalid action.'}, status=status.HTTP_400_BAD_REQUEST)

    return Response({'success': True, 'booking': _serialize_booking(booking)})


@api_view(['POST'])
def booking_pay_init_view(request, booking_id):
    """Initialize real Paystack Checkout to fund a negotiated ServiceBooking Escrow (5% LocalFix fee)."""
    booking = ServiceBooking.objects.filter(id=booking_id).first()
    if not booking:
        return Response({'success': False, 'error': 'Booking not found.'}, status=status.HTTP_404_NOT_FOUND)
    if booking.escrow_paid and booking.status in ('escrow_funded', 'completed'):
        return Response({'success': True, 'already_paid': True, 'booking': _serialize_booking(booking)})
    if booking.status == 'cancelled':
        return Response({'success': False, 'error': 'Cannot pay for a cancelled booking.'}, status=status.HTTP_400_BAD_REQUEST)

    budget_usd = Decimal(booking.budget_usd or 0).quantize(Decimal('0.01'))
    if budget_usd <= 0:
        return Response({'success': False, 'error': 'Negotiate and agree on a price greater than $0 before funding Escrow.'}, status=status.HTTP_400_BAD_REQUEST)

    paystack_key = os.environ.get('PAYSTACK_SECRET_KEY', '').strip()
    if not paystack_key:
        return Response({'success': False, 'error': 'Paystack is not configured on the server yet.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    req_currency = (request.data.get('currency') or booking.paid_currency or 'NGN').strip().upper()
    currency_rates = _BOOKING_CURRENCY_RATES
    paystack_supported = {'NGN', 'GHS', 'ZAR', 'KES', 'USD', 'XOF'}

    # Use the EXACT local amount typed by the user (never double-multiply Naira by 1,550!)
    explicit_local = Decimal('0.00')
    try:
        if request.data.get('amount_local') not in (None, ''):
            explicit_local = Decimal(str(request.data.get('amount_local'))).quantize(Decimal('0.01'))
    except Exception:
        explicit_local = Decimal('0.00')

    stored_local = Decimal(booking.paid_amount_local or 0).quantize(Decimal('0.01'))
    stored_curr = (booking.paid_currency or '').strip().upper()

    if explicit_local > 0:
        local_amount = explicit_local
        local_curr = req_currency
    elif stored_local > 0 and stored_curr:
        local_amount = stored_local
        local_curr = stored_curr
    else:
        local_curr = req_currency
        local_amount = (budget_usd * currency_rates.get(req_currency, Decimal('1'))).quantize(Decimal('0.01'))

    if local_curr in paystack_supported:
        charge_currency = local_curr
        charge_amount = local_amount
    else:
        # Convert non-Paystack currency (e.g. GBP/EUR) into NGN via USD
        usd_equiv = (local_amount / currency_rates.get(local_curr, Decimal('1'))).quantize(Decimal('0.01'))
        charge_currency = 'NGN'
        charge_amount = (usd_equiv * currency_rates['NGN']).quantize(Decimal('0.01'))

    if charge_currency == 'NGN' and charge_amount < Decimal('100'):
        return Response(
            {
                'success': False,
                'error': f'Paystack minimum in Nigeria is ₦100 (current price is ₦{float(charge_amount):,.2f}). Tap Negotiate Price to set at least ₦100.',
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    ref = f'LF-ESC-{booking.id}-{secrets.token_hex(4).upper()}'
    payer_email = (request.data.get('email') or booking.customer_email or '').strip().lower()
    fee_pct = _get_platform_fee_percent()
    fee_usd = (budget_usd * fee_pct / Decimal('100')).quantize(Decimal('0.01'))
    net_usd = (budget_usd - fee_usd).quantize(Decimal('0.01'))

    def _call_paystack(curr, amt_decimal):
        amount_minor = max(100, int((amt_decimal * 100).quantize(Decimal('1'))))
        payload = json.dumps({
            'email': payer_email,
            'amount': amount_minor,
            'currency': curr,
            'reference': ref,
            'metadata': {
                'type': 'escrow_booking',
                'booking_id': booking.id,
                'booking_code': booking.booking_code,
                'artisan_email': booking.artisan_email,
                'platform_fee_percent': float(fee_pct),
                'platform_fee_usd': float(fee_usd),
                'artisan_payout_usd': float(net_usd),
            },
        }).encode('utf-8')
        req = urllib.request.Request(
            'https://api.paystack.co/transaction/initialize',
            data=payload,
            headers={
                'Authorization': f'Bearer {paystack_key}',
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'User-Agent': 'LocalFix-Backend/1.0 (https://localfix.app)',
            },
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode('utf-8'))

    try:
        try:
            pdata = _call_paystack(charge_currency, charge_amount)
        except urllib.error.HTTPError as http_err:
            err_body = http_err.read().decode('utf-8', errors='ignore')
            if charge_currency != 'NGN' and http_err.code in (400, 403):
                charge_currency = 'NGN'
                charge_amount = (budget_usd * currency_rates['NGN']).quantize(Decimal('0.01'))
                pdata = _call_paystack('NGN', charge_amount)
            else:
                return Response(
                    {'success': False, 'error': f'Paystack HTTP {http_err.code}: {err_body[:220]}'},
                    status=status.HTTP_502_BAD_GATEWAY,
                )
        auth_url = (pdata.get('data') or {}).get('authorization_url')
        if not pdata.get('status') or not auth_url:
            return Response(
                {'success': False, 'error': pdata.get('message') or 'Paystack initialization failed.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        booking.paystack_reference = ref
        booking.paid_currency = charge_currency
        booking.paid_amount_local = charge_amount
        booking.client_agreed = True
        booking.save(update_fields=['paystack_reference', 'paid_currency', 'paid_amount_local', 'client_agreed'])

        PaymentTransaction.objects.create(
            user_email=payer_email,
            plan='escrow',
            provider='paystack',
            reference=ref,
            amount_minor=max(100, int((charge_amount * 100).quantize(Decimal('1')))),
            currency=charge_currency,
            status='pending',
        )
        return Response({
            'success': True,
            'reference': ref,
            'authorization_url': auth_url,
            'charge_currency': charge_currency,
            'charge_amount': float(charge_amount),
            'budget_usd': float(budget_usd),
            'platform_fee_percent': float(fee_pct),
            'platform_fee_usd': float(fee_usd),
            'artisan_payout_usd': float(net_usd),
        })
    except Exception as exc:
        return Response({'success': False, 'error': f'Paystack Escrow init error: {exc}'}, status=status.HTTP_502_BAD_GATEWAY)


@api_view(['POST'])
def booking_pay_verify_view(request, booking_id):
    """Verify real Paystack Escrow payment and unlock Escrow custody + PDF Receipt."""
    booking = ServiceBooking.objects.filter(id=booking_id).first()
    if not booking:
        return Response({'success': False, 'error': 'Booking not found.'}, status=status.HTTP_404_NOT_FOUND)
    if booking.escrow_paid and booking.status in ('escrow_funded', 'completed'):
        return Response({'success': True, 'paid': True, 'booking': _serialize_booking(booking)})

    ref = (request.data.get('reference') or booking.paystack_reference or '').strip()
    if not ref:
        return Response({'success': False, 'error': 'No Paystack reference found for this booking.'}, status=status.HTTP_400_BAD_REQUEST)

    paystack_key = os.environ.get('PAYSTACK_SECRET_KEY', '').strip()
    if not paystack_key:
        return Response({'success': False, 'error': 'Paystack is not configured on the server.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    try:
        req = urllib.request.Request(
            f'https://api.paystack.co/transaction/verify/{urllib.parse.quote(ref)}',
            headers={
                'Authorization': f'Bearer {paystack_key}',
                'Accept': 'application/json',
                'User-Agent': 'LocalFix-Backend/1.0 (https://localfix.app)',
            },
            method='GET',
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            pdata = json.loads(resp.read().decode('utf-8'))
        tx_status = ((pdata.get('data') or {}).get('status') or '').lower()
        if pdata.get('status') and tx_status == 'success':
            _mark_booking_escrow_paid(booking, ref)
            return Response({
                'success': True,
                'paid': True,
                'message': 'Escrow funded via Paystack! Official PDF Receipt is now unlocked.',
                'booking': _serialize_booking(booking),
            })
        return Response(
            {
                'success': False,
                'paid': False,
                'error': f'Payment not completed yet (Paystack status: {tx_status or "pending"}). Complete checkout and tap Verify again.',
            },
            status=status.HTTP_402_PAYMENT_REQUIRED,
        )
    except Exception as exc:
        return Response({'success': False, 'error': f'Paystack verification error: {exc}'}, status=status.HTTP_502_BAD_GATEWAY)


@api_view(['GET'])
def booking_receipt_view(request, booking_id):
    """Generates an official printable LocalFix Escrow Receipt (HTML or JSON) ONLY after verified Paystack payment."""
    from django.http import HttpResponse
    booking = ServiceBooking.objects.filter(id=booking_id).first()
    if not booking:
        return Response({'success': False, 'error': 'Booking not found.'}, status=status.HTTP_404_NOT_FOUND)
    if not booking.escrow_paid or booking.status not in ('escrow_funded', 'completed'):
        if (request.query_params.get('format') or '').lower() == 'json':
            return Response(
                {
                    'success': False,
                    'error': 'Official PDF Receipt is locked until real Escrow payment is verified via Paystack.',
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        locked_html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Receipt Locked</title></head>
        <body style="font-family:sans-serif;background:#12161F;color:#F4F6FA;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:20px;">
        <div style="max-width:460px;background:#1B212E;border:1px solid #F58220;border-radius:18px;padding:28px;text-align:center;">
          <h2 style="color:#F58220;margin-top:0;">🔒 Official Receipt Locked</h2>
          <p style="color:#CBD5E1;line-height:1.6;">Booking <strong>{booking.booking_code}</strong> is still in negotiation and has not been funded via Paystack yet. Complete Escrow payment first to unlock your verified LocalFix PDF Receipt.</p>
        </div></body></html>"""
        return HttpResponse(locked_html, status=403, content_type='text/html; charset=utf-8')
    data = _serialize_booking(booking)
    if (request.query_params.get('format') or '').lower() == 'json':
        return Response({'success': True, 'receipt': data})

    paid_local_line = (
        f"<div class=\"row\"><span class=\"muted\">Paystack Verified Ref</span><strong>{data['paystack_reference']} ({data['paid_currency']} {data['paid_amount_local']:,.2f})</strong></div>"
        if data['paystack_reference'] else ''
    )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>LocalFix Escrow Receipt #{data['booking_code']}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background:#12161F; color:#F4F6FA; margin:0; padding:24px; }}
    .card {{ max-width:620px; margin:0 auto; background:#1B212E; border:1px solid #2D3648; border-radius:20px; overflow:hidden; box-shadow:0 20px 50px rgba(0,0,0,0.45); }}
    .hdr {{ background:linear-gradient(135deg,#1580D8,#0D47A1); padding:22px 24px; border-bottom:3px solid #F58220; display:flex; justify-content:space-between; align-items:center; }}
    .hdr h1 {{ margin:0; font-size:20px; font-weight:900; }}
    .hdr span {{ background:#10B981; color:#fff; padding:4px 10px; border-radius:999px; font-size:11px; font-weight:800; text-transform:uppercase; }}
    .body {{ padding:24px; }}
    .row {{ display:flex; justify-content:space-between; padding:10px 0; border-bottom:1px solid #2D3648; font-size:14px; gap:12px; }}
    .row strong {{ color:#FFFFFF; text-align:right; }}
    .muted {{ color:#94A3B8; }}
    .total {{ background:#242B3A; border-radius:14px; padding:14px 16px; margin-top:16px; }}
    .btn {{ display:inline-block; margin-top:18px; background:#1580D8; color:#fff; border:none; padding:11px 20px; border-radius:12px; font-weight:800; cursor:pointer; font-size:14px; }}
    @media print {{ body {{ background:#fff; color:#111; padding:0; }} .card {{ box-shadow:none; border:1px solid #ccc; background:#fff; color:#111; }} .row strong {{ color:#111; }} .btn {{ display:none; }} }}
  </style>
</head>
<body>
  <div class="card">
    <div class="hdr">
      <div>
        <h1>LocalFix Official Escrow Receipt</h1>
        <div style="font-size:12px;opacity:.85;margin-top:3px;">Ref: {data['booking_code']} · Paid: {(data['paid_at'] or data['created_at'])[:10]}</div>
      </div>
      <span>✔ PAYSTACK VERIFIED · {data['status'].replace('_',' ')}</span>
    </div>
    <div class="body">
      <div class="row"><span class="muted">Client</span><strong>{data['customer_name']} ({data['customer_email']})</strong></div>
      <div class="row"><span class="muted">Artisan / Fixer</span><strong>{data['artisan_name']} · {data['artisan_trade']}</strong></div>
      <div class="row"><span class="muted">Service</span><strong>{data['service_description']}</strong></div>
      <div class="row"><span class="muted">Location & Slot</span><strong>{data['location']} · {data['schedule_slot']}</strong></div>
      {paid_local_line}
      <div class="total">
        <div class="row" style="border:none;padding:4px 0;"><span class="muted">Total Paid via Paystack</span><strong>${data['budget_usd']:.2f} USD</strong></div>
        <div class="row" style="border:none;padding:4px 0;"><span class="muted">LocalFix Escrow Protection Fee ({data['platform_fee_percent']:.1f}%)</span><strong style="color:#F58220;">-${data['platform_fee_usd']:.2f} USD</strong></div>
        <div class="row" style="border:none;padding:6px 0 0;font-size:16px;"><span style="color:#38BDF8;font-weight:800;">Artisan Net Payout (95%)</span><strong style="color:#10B981;">${data['artisan_payout_usd']:.2f} USD</strong></div>
      </div>
      <button class="btn" onclick="window.print()">Print / Save as PDF</button>
    </div>
  </div>
</body>
</html>"""
    return HttpResponse(html, content_type='text/html; charset=utf-8')


@api_view(['GET', 'POST'])
def referrals_view(request):
    """Invite & Earn Coins: GET returns unique referral code & stats; POST applies a friend's code (+200 coins each)."""
    email = (
        request.query_params.get('email')
        or request.data.get('email')
        or request.headers.get('X-User-Email')
        or ''
    ).strip().lower()
    if not email:
        return Response({'success': False, 'error': 'email is required.'}, status=status.HTTP_400_BAD_REQUEST)
    prof = UserProfile.objects.filter(email__iexact=email).first()
    if not prof:
        return Response({'success': False, 'error': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

    if not prof.referral_code:
        prof.referral_code = f'LF-{secrets.token_hex(3).upper()}'
        prof.save(update_fields=['referral_code'])

    if request.method == 'GET':
        invited_count = UserProfile.objects.filter(referred_by__iexact=prof.email).count()
        return Response({
            'success': True,
            'referral_code': prof.referral_code,
            'referred_by': prof.referred_by,
            'invited_count': invited_count,
            'referral_bonus_coins': int(prof.referral_bonus_coins or 0),
            'wallet_coins': int(prof.wallet_coins or 0),
            'reward_per_invite': 200,
        })

    code = (request.data.get('code') or '').strip().upper()
    if not code:
        return Response({'success': False, 'error': 'Please enter a referral code.'}, status=status.HTTP_400_BAD_REQUEST)
    if prof.referred_by:
        return Response({'success': False, 'error': 'You have already claimed a referral bonus.'}, status=status.HTTP_400_BAD_REQUEST)
    if code == prof.referral_code:
        return Response({'success': False, 'error': 'You cannot use your own referral code.'}, status=status.HTTP_400_BAD_REQUEST)

    inviter = UserProfile.objects.filter(referral_code__iexact=code).first()
    if not inviter:
        return Response({'success': False, 'error': 'Referral code not found. Double-check the code and try again.'}, status=status.HTTP_404_NOT_FOUND)

    bonus = 0
    prof.referred_by = inviter.email
    prof.save(update_fields=['referred_by'])

    _push_notification(
        recipient_email=inviter.email,
        actor_email=prof.email,
        actor_name=prof.name,
        notif_type='general',
        title='🎉 New Friend Joined With Your Code!',
        body=f'{prof.name} joined LocalFix using your ambassador code {code}!',
    )
    return Response({
        'success': True,
        'bonus_coins': bonus,
        'wallet_coins': int(prof.wallet_coins or 0),
        'message': f'🎉 Linked to {inviter.name}\'s LocalFix Ambassador network!',
    })


def _ai_verify_kyc_submission(prof):
    """Backend AI Verification Checker for dropped KYC info (format + fraud signals + optional Gemini AI review)."""
    id_type = (prof.kyc_id_type or '').strip()
    id_num = (prof.kyc_id_number or '').strip()
    clean_num = ''.join(ch for ch in id_num if ch.isalnum())
    score = 50
    notes = []

    if not clean_num or len(clean_num) < 6:
        score -= 35
        notes.append('ID number too short')
    elif len(set(clean_num.lower())) <= 2 or clean_num.lower() in ('123456', '12345678', '123456789', '1234567890', '12345678901', '00000000', 'test123', 'abcdef'):
        score = 12
        notes.append('Flagged as placeholder/repeated characters')
    else:
        lt = id_type.lower()
        if 'nin' in lt or 'bvn' in lt:
            if clean_num.isdigit() and len(clean_num) == 11:
                score += 30
                notes.append('Valid 11-digit NIN/BVN format')
            else:
                score -= 15
                notes.append('Expected 11 numeric digits for NIN/BVN')
        elif 'passport' in lt:
            if 7 <= len(clean_num) <= 10:
                score += 28
                notes.append('Valid Passport alphanumeric length')
            else:
                score -= 10
                notes.append('Unusual Passport length')
        elif 'driver' in lt:
            if 8 <= len(clean_num) <= 16:
                score += 25
                notes.append('Valid Driver License format')
        else:
            if len(clean_num) >= 8:
                score += 24
                notes.append('Valid National ID length')

    if prof.name and len(prof.name.strip().split()) >= 2:
        score += 10
        notes.append('Full name present')
    if prof.city and 'detecting' not in prof.city.lower():
        score += 6
        notes.append(f'GPS city: {prof.city}')
    if prof.phone and len(prof.phone.strip()) >= 7:
        score += 6
        notes.append('Phone on file')

    score = max(5, min(98, score))

    # Optional Gemini AI verification review if GEMINI_API_KEY is configured
    gemini_key = os.environ.get('GEMINI_API_KEY', '').strip()
    if gemini_key:
        try:
            prompt = (
                f"You are LocalFix KYC AI Verifier. Review this ID submission for obvious fraud/gibberish only "
                f"(do not ask for private info). Name: '{prof.name}', Role: '{prof.role}', Trade: '{prof.trade}', "
                f"City: '{prof.city}', ID Type: '{id_type}', ID Length: {len(clean_num)}, Masked: '{clean_num[:3]}***{clean_num[-2:]}'. "
                f"Reply in 1 short sentence with a risk verdict (LOW/MEDIUM/HIGH RISK) and reason."
            )
            body = json.dumps({'contents': [{'parts': [{'text': prompt}]}], 'generationConfig': {'maxOutputTokens': 80}}).encode('utf-8')
            req = urllib.request.Request(
                f'https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={gemini_key}',
                data=body,
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                gdata = json.loads(resp.read().decode('utf-8'))
            ai_verdict = gdata['candidates'][0]['content']['parts'][0]['text'].strip()
            if ai_verdict:
                notes.append(f'Gemini AI: {ai_verdict[:160]}')
                if 'HIGH RISK' in ai_verdict.upper():
                    score = min(score, 25)
                elif 'LOW RISK' in ai_verdict.upper():
                    score = max(score, 85)
        except Exception:
            pass

    return score, ' · '.join(notes)


@api_view(['POST'])
def kyc_submit_view(request):
    """Artisan / User KYC ID Verification submission with AI Verification Check + Paystack fee."""
    email = (request.data.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    if not email:
        return Response({'success': False, 'error': 'email is required.'}, status=status.HTTP_400_BAD_REQUEST)
    prof = UserProfile.objects.filter(email__iexact=email).first()
    if not prof:
        return Response({'success': False, 'error': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

    prof.kyc_id_type = (request.data.get('id_type') or 'National ID / NIN').strip()[:40]
    prof.kyc_id_number = (request.data.get('id_number') or '').strip()[:80]
    prof.kyc_document_url = (request.data.get('document_url') or '').strip()
    prof.kyc_selfie_url = (request.data.get('selfie_url') or '').strip()
    ai_score, ai_notes = _ai_verify_kyc_submission(prof)
    prof.kyc_ai_score = ai_score
    prof.kyc_ai_notes = ai_notes
    prof.kyc_status = 'pending'
    prof.save(update_fields=['kyc_id_type', 'kyc_id_number', 'kyc_document_url', 'kyc_selfie_url', 'kyc_ai_score', 'kyc_ai_notes', 'kyc_status'])

    try:
        fee_usd = Decimal(os.environ.get('KYC_FEE_USD', '5.00').strip())
    except Exception:
        fee_usd = Decimal('5.00')

    req_currency = (request.data.get('currency') or prof.currency_code or 'NGN').strip().upper()
    currency_rates = {
        'USD': Decimal('1'), 'NGN': Decimal(os.environ.get('USD_TO_NGN_RATE', '1550')),
        'GHS': Decimal('15.5'), 'KES': Decimal('130'), 'ZAR': Decimal('18.5'),
        'XOF': Decimal('605'), 'GBP': Decimal('0.79'), 'EUR': Decimal('0.92'),
        'CAD': Decimal('1.38'), 'AUD': Decimal('1.53'), 'AED': Decimal('3.67'),
        'INR': Decimal('84'), 'UGX': Decimal('3700'), 'TZS': Decimal('2650'),
        'EGP': Decimal('49'), 'BRL': Decimal('5.7'),
    }
    try:
        custom_local = request.data.get('amount_local')
        local_amount = Decimal(str(custom_local)).quantize(Decimal('0.01')) if custom_local else (
            fee_usd * currency_rates.get(req_currency, Decimal('1'))
        ).quantize(Decimal('0.01'))
    except Exception:
        local_amount = (fee_usd * currency_rates.get(req_currency, Decimal('1'))).quantize(Decimal('0.01'))

    ref = f'LF-KYC-{secrets.token_hex(5).upper()}'
    paystack_key = os.environ.get('PAYSTACK_SECRET_KEY', '').strip()
    paystack_supported = {'NGN', 'GHS', 'ZAR', 'KES', 'USD', 'XOF'}
    charge_currency = req_currency if req_currency in paystack_supported else 'USD'
    charge_amount = local_amount if charge_currency == req_currency else fee_usd

    checkout_url = ''
    if paystack_key and charge_amount > 0:
        try:
            payload = json.dumps({
                'email': email,
                'amount': int((charge_amount * 100).quantize(Decimal('1'))),
                'currency': charge_currency,
                'reference': ref,
                'metadata': {
                    'type': 'kyc_verification',
                    'email': email,
                    'id_type': prof.kyc_id_type,
                    'display_currency': req_currency,
                    'display_amount': float(local_amount),
                },
            }).encode('utf-8')
            req = urllib.request.Request(
                'https://api.paystack.co/transaction/initialize',
                data=payload,
                headers={'Authorization': f'Bearer {paystack_key}', 'Content-Type': 'application/json', 'Accept': 'application/json', 'User-Agent': 'LocalFix-Backend/1.0 (https://localfix.app)'},
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                pdata = json.loads(resp.read().decode('utf-8'))
            if pdata.get('status') and pdata.get('data', {}).get('authorization_url'):
                checkout_url = pdata['data']['authorization_url']
        except Exception:
            checkout_url = ''

    return Response({
        'success': True,
        'kyc_status': 'pending',
        'reference': ref,
        'fee_usd': float(fee_usd),
        'currency': req_currency,
        'amount_local': float(local_amount),
        'checkout_url': checkout_url,
        'message': (
            'KYC submitted! Complete the small verification fee on Paystack for priority Admin approval.'
            if checkout_url
            else f'KYC submitted (Verification fee: {req_currency} {local_amount}). Add PAYSTACK_SECRET_KEY on Render to open live Paystack checkout.'
        ),
    })


# ---- REAL MARKETPLACE (BUY, SELL & RENT + VERIFIED SELLER PRIORITY) ----

def _serialize_marketplace_listing(listing, profiles_by_email, now):
    em = (listing.seller_email or '').strip().lower()
    prof = profiles_by_email.get(em)
    is_company = bool(prof and (prof.is_company_verified or em.endswith('@localfix.com')))
    is_paid = bool(prof and prof.verified_until and prof.verified_until > now)
    is_verified = is_company or is_paid
    is_online_now = False
    last_seen_iso = None
    if prof:
        last_seen_iso = prof.last_seen_at.isoformat() if prof.last_seen_at else (
            prof.updated_at.isoformat() if prof.updated_at else None
        )
        if prof.is_online and prof.last_seen_at:
            is_online_now = (now - prof.last_seen_at) <= timedelta(seconds=120)
    return {
        'id': listing.id,
        'seller_email': listing.seller_email,
        'seller_name': (prof.name if prof and prof.name else listing.seller_name),
        'seller_avatar': (prof.avatar_url if prof and prof.avatar_url else listing.seller_avatar),
        'seller_role': (prof.role if prof else listing.seller_role),
        'seller_trade': (prof.trade if prof and prof.trade else listing.seller_role),
        'seller_is_verified': is_verified,
        'seller_is_company': is_company,
        'seller_is_online': is_online_now,
        'seller_last_seen_at': last_seen_iso,
        'listing_type': listing.listing_type,
        'title': listing.title,
        'description': listing.description,
        'category': listing.category,
        'condition': listing.condition,
        'price_usd': float(listing.price_usd),
        'rent_unit': listing.rent_unit or 'day',
        'deposit_usd': float(listing.deposit_usd),
        'location': listing.location or (prof.city if prof and prof.city else 'Global'),
        'image_url': listing.image_url,
        'is_available': listing.is_available,
        'created_at': listing.created_at.isoformat(),
    }


@api_view(['GET', 'POST'])
@parser_classes([JSONParser, MultiPartParser, FormParser])
def marketplace_view(request):
    now = timezone.now()
    if request.method == 'GET':
        listing_type = (request.query_params.get('listing_type') or '').strip().lower()
        category = (request.query_params.get('category') or '').strip()
        qs = MarketplaceListing.objects.filter(is_available=True).order_by('-created_at')
        if listing_type in ('sale', 'rent'):
            qs = qs.filter(listing_type=listing_type)
        if category and category.lower() != 'all':
            qs = qs.filter(category__iexact=category)

        profiles_by_email = {p.email.lower(): p for p in UserProfile.objects.all()}
        items = [_serialize_marketplace_listing(l, profiles_by_email, now) for l in qs]
        # Option A + C Priority: Verified Sellers appear first, then newest!
        items.sort(key=lambda x: (1 if x['seller_is_verified'] else 0, x['created_at']), reverse=True)
        return Response({'success': True, 'count': len(items), 'listings': items})

    seller_email = (request.data.get('seller_email') or request.headers.get('X-User-Email') or '').strip().lower()
    title = (request.data.get('title') or '').strip()
    if not seller_email or not title:
        return Response(
            {'success': False, 'error': 'seller_email and title are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    prof = UserProfile.objects.filter(email__iexact=seller_email).first()
    is_verified = bool(
        prof and (
            prof.is_company_verified
            or seller_email.endswith('@localfix.com')
            or (prof.verified_until and prof.verified_until > now)
        )
    )
    # Option A + C limit: Unverified accounts can post up to 2 active listings; Verified accounts get unlimited!
    if not is_verified:
        active_count = MarketplaceListing.objects.filter(seller_email__iexact=seller_email, is_available=True).count()
        if active_count >= 2:
            return Response(
                {
                    'success': False,
                    'error': 'Unverified profiles can post up to 2 active Marketplace listings. Verify your profile for unlimited listings & top Verified Seller placement!',
                    'requires_verification': True,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

    listing_type = (request.data.get('listing_type') or 'sale').strip().lower()
    if listing_type not in ('sale', 'rent'):
        listing_type = 'sale'
    rent_unit = (request.data.get('rent_unit') or 'day').strip().lower()
    if rent_unit not in ('hour', 'day', 'week'):
        rent_unit = 'day'

    try:
        price_usd = max(0.0, float(request.data.get('price_usd') or 0))
    except (TypeError, ValueError):
        price_usd = 0.0
    try:
        deposit_usd = max(0.0, float(request.data.get('deposit_usd') or 0))
    except (TypeError, ValueError):
        deposit_usd = 0.0

    listing = MarketplaceListing.objects.create(
        seller_email=seller_email,
        seller_name=(request.data.get('seller_name') or (prof.name if prof else seller_email.split('@')[0])).strip(),
        seller_avatar=(request.data.get('seller_avatar') or (prof.avatar_url if prof else '')).strip(),
        seller_role=(request.data.get('seller_role') or (prof.role if prof else 'Member')).strip(),
        listing_type=listing_type,
        title=title[:160],
        description=(request.data.get('description') or '').strip()[:1000],
        category=(request.data.get('category') or 'Power Tools').strip()[:60],
        condition=(request.data.get('condition') or 'Good').strip()[:40],
        price_usd=price_usd,
        rent_unit=rent_unit,
        deposit_usd=deposit_usd if listing_type == 'rent' else 0.0,
        location=(request.data.get('location') or (prof.city if prof and prof.city else 'Global')).strip()[:160],
        image_url=(request.data.get('image_url') or '').strip(),
        is_available=True,
    )
    profiles_by_email = {seller_email: prof} if prof else {}
    return Response(
        {'success': True, 'listing': _serialize_marketplace_listing(listing, profiles_by_email, now)},
        status=status.HTTP_201_CREATED,
    )


@api_view(['DELETE'])
def marketplace_delete_view(request, listing_id):
    email = (request.query_params.get('email') or request.headers.get('X-User-Email') or '').strip().lower()
    listing = MarketplaceListing.objects.filter(id=listing_id).first()
    if not listing:
        return Response({'success': True})
    if email and listing.seller_email.lower() != email:
        return Response({'success': False, 'error': 'Only the seller can delete this listing.'}, status=status.HTTP_403_FORBIDDEN)
    listing.delete()
    return Response({'success': True})


@api_view(['POST'])
def marketplace_rent_request_view(request, listing_id):
    listing = MarketplaceListing.objects.filter(id=listing_id, is_available=True).first()
    if not listing:
        return Response({'success': False, 'error': 'Listing not found or unavailable.'}, status=status.HTTP_404_NOT_FOUND)
    renter_email = (request.data.get('renter_email') or '').strip().lower()
    renter_name = (request.data.get('renter_name') or renter_email.split('@')[0] or 'Renter').strip()
    try:
        duration_count = max(1, int(request.data.get('duration_count') or 1))
    except (TypeError, ValueError):
        duration_count = 1
    unit = listing.rent_unit or 'day'
    total_rent = float(listing.price_usd) * duration_count
    deposit = float(listing.deposit_usd)

    _push_notification(
        recipient_email=listing.seller_email,
        actor_email=renter_email,
        actor_name=renter_name,
        notif_type='marketplace',
        title=f'Rental Request: {listing.title}',
        body=f'{renter_name} wants to rent for {duration_count} {unit}(s) (${total_rent:.2f} + ${deposit:.2f} Escrow deposit).',
        ref_id=str(listing.id),
    )
    return Response({
        'success': True,
        'total_rent_usd': total_rent,
        'deposit_usd': deposit,
        'message': f'Rental request sent to {listing.seller_name}!',
    })


# ---- LOCALFIX AI ASSISTANT (CLIENT & ARTISAN EXPERT CONCIERGE) ----

def _find_recommended_users_for_ai(question: str, city: str = ''):
    """Query live UserProfile records to recommend real users/artisans matching the user's question."""
    q = (question or '').lower()
    city_clean = (city or '').strip()
    if city_clean.lower() in ('your area', 'global', 'worldwide', 'unknown', ''):
        city_clean = ''

    trade_map = {
        'plumb': ['plumb', 'pipe', 'leak', 'water', 'toilet', 'sink', 'tap', 'drain', 'pump', 'borehole', 'bathroom'],
        'electr': ['electr', 'wiring', 'breaker', 'socket', 'light', 'fuse', 'panel', 'switch', 'power', 'spark'],
        'solar': ['solar', 'inverter', 'battery', 'panel', 'charge controller', 'lithium'],
        'ac': ['ac', 'hvac', 'aircon', 'air condition', 'cooling', 'fridge', 'freezer', 'refrigerator', 'compressor'],
        'mechanic': ['car', 'auto', 'mechanic', 'engine', 'brake', 'gearbox', 'radiator', 'tyre', 'tire', 'vehicle'],
        'generator': ['generator', 'gen ', 'mikano', 'perkins', 'carburetor', 'starter'],
        'phone': ['phone', 'iphone', 'android', 'screen', 'charging port', 'laptop', 'computer', 'pc', 'tv', 'electronics', 'tech'],
        'carpent': ['wood', 'door', 'furniture', 'cabinet', 'roof', 'ceiling', 'wardrobe', 'chair', 'table', 'carpent'],
        'paint': ['paint', 'wall', 'plaster', 'pop ', 'screeding', 'coat', 'decor'],
        'weld': ['weld', 'gate', 'iron', 'metal', 'burglary', 'steel', 'fabricat'],
        'mason': ['tile', 'brick', 'mason', 'cement', 'concrete', 'block', 'build', 'construct'],
        'appliance': ['washing machine', 'microwave', 'oven', 'blender', 'iron', 'fan', 'cooker', 'appliance'],
        'locksmith': ['lock', 'key', 'padlock', 'safe', 'handle', 'hinge'],
    }

    matched_terms = []
    for trade_key, keywords in trade_map.items():
        if any(k in q for k in keywords):
            matched_terms.append(trade_key)
            matched_terms.extend([k.strip() for k in keywords[:4]])

    wants_recommendation = bool(matched_terms) or any(
        w in q for w in (
            'recommend', 'who can', 'find me', 'suggest', 'artisan', 'fixer', 'technician',
            'plumber', 'electrician', 'mechanic', 'carpenter', 'painter', 'welder',
            'near me', 'best', 'users on the app', 'people on the app', 'hire', 'someone to fix',
        )
    )
    if not wants_recommendation:
        return []

    qs = UserProfile.objects.all()
    if matched_terms:
        trade_q = Q()
        for term in matched_terms[:12]:
            trade_q |= (
                Q(trade__icontains=term)
                | Q(bio__icontains=term)
                | Q(name__icontains=term)
            )
        candidates = list(qs.filter(trade_q).order_by('-is_company_verified', '-updated_at')[:12])
    else:
        candidates = list(qs.filter(role__iexact='artisan').order_by('-is_company_verified', '-updated_at')[:12])

    # Fallback: if no trade-specific match yet, recommend available Artisans or active members on the app
    if not candidates:
        candidates = list(qs.filter(role__iexact='artisan').order_by('-is_company_verified', '-updated_at')[:8])
    if not candidates:
        candidates = list(qs.order_by('-is_company_verified', '-updated_at')[:6])

    # Score by city match + verified status + Artisan role
    def _score(p):
        sc = 0
        if (p.role or '').lower() == 'artisan':
            sc += 30
        if p.is_company_verified or (p.verified_until and p.verified_until > timezone.now()):
            sc += 25
        if city_clean and city_clean.lower() in (p.city or '').lower():
            sc += 40
        if any(tok in (p.name or '').lower() or tok in (p.trade or '').lower() for tok in q.split() if len(tok) > 2):
            sc += 20
        return sc

    candidates.sort(key=_score, reverse=True)
    now = timezone.now()
    result = []
    for p in candidates[:5]:
        is_ver = bool(p.is_company_verified or (p.verified_until and p.verified_until > now))
        result.append({
            'id': p.id,
            'name': p.name or p.email.split('@')[0],
            'email': p.email,
            'handle': p.handle or '',
            'role': p.role or 'Artisan',
            'trade': p.trade or 'Verified Fixer',
            'city': p.city or 'Global',
            'country': p.country_code or '',
            'avatar_url': p.avatar_url or '',
            'bio': (p.bio or '')[:140],
            'is_verified': is_ver,
            'is_company_verified': bool(p.is_company_verified),
        })
    return result


@api_view(['POST'])
def localfix_ai_ask_view(request):
    question = (request.data.get('question') or '').strip()
    role = (request.data.get('role') or 'Customer').strip()
    city = (request.data.get('city') or 'your area').strip()
    currency = (request.data.get('currency') or 'USD').strip().upper()
    user_name = (request.data.get('user_name') or 'there').strip()

    if not question:
        return Response({'success': False, 'error': 'Please enter a question for LocalFix AI.'}, status=status.HTTP_400_BAD_REQUEST)

    total_pros = UserProfile.objects.filter(role__iexact='Artisan').count()
    total_users = UserProfile.objects.count()
    total_posts = FeedPost.objects.count()
    fee_pct = float(_get_platform_fee_percent())
    recommended_users = _find_recommended_users_for_ai(question, city)

    rec_context_lines = []
    for u in recommended_users:
        badge = ' [Verified]' if u['is_verified'] else ''
        rec_context_lines.append(
            f"- {u['name']}{badge} | Trade: {u['trade']} | Role: {u['role']} | Location: {u['city']} | Email: {u['email']}"
        )
    rec_context_str = (
        'REAL REGISTERED LOCALFIX USERS MATCHING THIS REQUEST (recommend them by name, trade, and city, and tell the user they can tap their card below to View Profile or Book!):\n'
        + '\n'.join(rec_context_lines)
        if rec_context_lines
        else 'No specific user filter matched; remind the user they can search or browse Nearby/Worldwide Map to find fixers.'
    )

    # 1. Real Conversational AI (Gemini 2.5/2.0/1.5 Flash -> Groq Llama 3.3 -> OpenAI)
    gemini_key = (
        os.environ.get('GEMINI_API_KEY')
        or os.environ.get('GOOGLE_API_KEY')
        or ''
    ).strip().strip('"').strip("'")
    groq_key = (os.environ.get('GROQ_API_KEY') or '').strip().strip('"').strip("'")
    openai_key = (os.environ.get('OPENAI_API_KEY') or '').strip().strip('"').strip("'")
    ai_debug = 'no_llm_key_configured'

    system_context = (
        'You are LocalFix AI — a brilliant, natural, conversational AI assistant (just like ChatGPT/Gemini) built into BOTH the LocalFix Mobile App and the LocalFix Website. '
        'IMPORTANT: Respond intelligently, warmly, and directly to EVERYTHING the user asks — NEVER give a robotic menu or refuse normal questions! '
        'You can answer: '
        '(1) ANY general question in the world (science, math, history, sports, business, writing, coding, cooking, health info, everyday advice, jokes, translations); '
        '(2) ALL repair & fix questions (plumbing, electrical, solar/inverter, AC/HVAC, fridge, auto mechanic, generator, phone/laptop/TV, carpentry, painting, welding, masonry, appliances, DIY troubleshooting & safety); '
        '(3) Recommending REAL registered LocalFix users/artisans from our live database below whenever someone needs a fixer; '
        '(4) Everything about BOTH the LocalFix Mobile App and LocalFix Website. '
        f'Current User: {user_name} | Role: {role} | Location: {city} | Currency: {currency}. '
        f'Live Platform Stats: {total_pros} registered artisans/fixers, {total_users} total members, {total_posts} live repair posts. '
        f'{rec_context_str}\n\n'
        'LOCALFIX APP & WEBSITE FACTS (use when asked about LocalFix):\n'
        f'- Escrow & {fee_pct:.1f}% Fee: Anyone can enter their own price in their local currency and negotiate freely. Once agreed, Client taps "Pay & Fund Escrow" to pay via Paystack (unlocking the official Paystack-verified PDF Receipt). When finished, ONLY the Client taps "Release & Complete": LocalFix keeps {fee_pct:.1f}% and credits {100.0 - fee_pct:.1f}% to the Artisan Wallet.\n'
        '- Live Streams & Paid Fix Gifts: 24 animated Fix Gifts with custom music (zero free coins; buy coins via Paystack in 20+ currencies; TikTok-style 70% streamer / 30% LocalFix split; bank withdrawal with 4-digit PIN).\n'
        '- Features: Facebook-style Profiles with 4-column video grid & past video comments, Nearby & Worldwide Live GPS Map, Voice/Video Calls with ringtones, Marketplace with regional pricing, AI KYC Verification ($5 fee), Cloudinary fast video/photo CDN, and LocalFix Website sync.'
    )

    if gemini_key:
        ai_debug = 'gemini_attempted'
        for model_name in ('gemini-2.5-flash', 'gemini-2.0-flash', 'gemini-2.0-flash-lite', 'gemini-1.5-flash'):
            try:
                body = json.dumps({
                    'system_instruction': {'parts': [{'text': system_context}]},
                    'contents': [{'role': 'user', 'parts': [{'text': question}]}],
                    'generationConfig': {'temperature': 0.55, 'maxOutputTokens': 900},
                }).encode('utf-8')
                req = urllib.request.Request(
                    f'https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={gemini_key}',
                    data=body,
                    headers={'Content-Type': 'application/json', 'User-Agent': 'LocalFix-Backend/1.0'},
                    method='POST',
                )
                with urllib.request.urlopen(req, timeout=16) as resp:
                    gdata = json.loads(resp.read().decode('utf-8'))
                answer = gdata['candidates'][0]['content']['parts'][0]['text'].strip()
                if answer:
                    return Response({
                        'success': True,
                        'answer': answer,
                        'engine': model_name,
                        'recommended_users': recommended_users,
                    })
            except urllib.error.HTTPError as he:
                err_txt = he.read().decode('utf-8', errors='ignore')[:180]
                ai_debug = f'{model_name}_http_{he.code}:{err_txt}'
                print(f'[LocalFix AI] {ai_debug}')
                continue
            except Exception as exc:
                ai_debug = f'{model_name}_err:{str(exc)[:140]}'
                print(f'[LocalFix AI] {ai_debug}')
                continue

    if groq_key:
        groq_models = [
            'llama-3.3-70b-versatile',
            'llama-3.1-8b-instant',
            'meta-llama/llama-4-scout-17b-16e-instruct',
            'qwen/qwen3-32b',
            'openai/gpt-oss-20b',
        ]
        # Auto-discover live available Groq models if static list fails
        def _try_groq_model(m_name):
            body = json.dumps({
                'model': m_name,
                'messages': [
                    {'role': 'system', 'content': system_context},
                    {'role': 'user', 'content': question},
                ],
                'temperature': 0.55,
                'max_tokens': 900,
            }).encode('utf-8')
            req = urllib.request.Request(
                'https://api.groq.com/openai/v1/chat/completions',
                data=body,
                headers={
                    'Authorization': f'Bearer {groq_key}',
                    'Content-Type': 'application/json',
                    'Accept': 'application/json',
                    'User-Agent': 'LocalFix-Backend/1.0',
                },
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=16) as resp:
                odata = json.loads(resp.read().decode('utf-8'))
            return (odata['choices'][0]['message']['content'] or '').strip()

        for gm in groq_models:
            try:
                answer = _try_groq_model(gm)
                if answer:
                    return Response({
                        'success': True,
                        'answer': answer,
                        'engine': f'groq:{gm}',
                        'recommended_users': recommended_users,
                    })
            except urllib.error.HTTPError as he:
                err_txt = he.read().decode('utf-8', errors='ignore')[:180]
                ai_debug = f'groq_{gm}_http_{he.code}:{err_txt}'
                print(f'[LocalFix AI] {ai_debug}')
                if he.code in (401, 403):
                    break
                continue
            except Exception as exc:
                ai_debug = f'groq_{gm}_err:{str(exc)[:140]}'
                print(f'[LocalFix AI] {ai_debug}')
                continue

        # Dynamic model fallback via Groq /models endpoint
        try:
            mreq = urllib.request.Request(
                'https://api.groq.com/openai/v1/models',
                headers={
                    'Authorization': f'Bearer {groq_key}',
                    'Accept': 'application/json',
                    'User-Agent': 'LocalFix-Backend/1.0',
                },
                method='GET',
            )
            with urllib.request.urlopen(mreq, timeout=10) as mresp:
                mdata = json.loads(mresp.read().decode('utf-8'))
            for item in (mdata.get('data') or []):
                mid = (item.get('id') or '').strip()
                if not mid or any(bad in mid.lower() for bad in ('whisper', 'tts', 'guard', 'embed', 'vision')):
                    continue
                if mid in groq_models:
                    continue
                try:
                    answer = _try_groq_model(mid)
                    if answer:
                        return Response({
                            'success': True,
                            'answer': answer,
                            'engine': f'groq:{mid}',
                            'recommended_users': recommended_users,
                        })
                except Exception:
                    continue
        except Exception as exc:
            ai_debug = f'{ai_debug} | list_models_err:{str(exc)[:100]}'

    if openai_key:
        try:
            body = json.dumps({
                'model': 'gpt-4o-mini',
                'messages': [
                    {'role': 'system', 'content': system_context},
                    {'role': 'user', 'content': question},
                ],
                'temperature': 0.55,
                'max_tokens': 900,
            }).encode('utf-8')
            req = urllib.request.Request(
                'https://api.openai.com/v1/chat/completions',
                data=body,
                headers={
                    'Authorization': f'Bearer {openai_key}',
                    'Content-Type': 'application/json',
                },
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=16) as resp:
                odata = json.loads(resp.read().decode('utf-8'))
            answer = odata['choices'][0]['message']['content'].strip()
            if answer:
                return Response({
                    'success': True,
                    'answer': answer,
                    'engine': 'openai_gpt4o_mini',
                    'recommended_users': recommended_users,
                })
        except Exception as exc:
            ai_debug = f'openai_err:{str(exc)[:140]}'
            print(f'[LocalFix AI] {ai_debug}')

    # 2. Built-in Comprehensive LocalFix Expert AI Engine (App + Website + ALL Fixes + Live User Recommendations)
    q = question.lower()
    if any(w in q for w in ('book', 'hire', 'appointment', 'schedule', 'quote', 'request service')):
        answer = (
            "📅 **How to Book an Artisan on LocalFix (App & Website):**\n"
            "• Tap the orange **Book** button anywhere — on **Home posts**, **Watch reels**, **Search**, **Nearby/Worldwide Map**, **Chat header**, **AI Recommendations**, or **any User Profile** (and on the LocalFix Website Booking page).\n"
            "• Negotiate the price freely inside **Escrow Vault** until both Client and Artisan agree.\n"
            f"• Once agreed, tap **Pay & Fund Escrow** to pay safely via **Paystack** — your official PDF Receipt unlocks immediately, and LocalFix protects the job with a transparent **{fee_pct:.1f}% Escrow fee**!"
        )
    elif any(w in q for w in ('escrow', 'safe', 'money', 'scam', 'refund', 'dispute', 'milestone', 'fee', 'percentage', '5%', 'receipt', 'pdf')):
        answer = (
            f"🔐 **How LocalFix Escrow, {fee_pct:.1f}% Fee & Official PDF Receipts Work:**\n"
            "• **Step 1 — Negotiate (Free):** Client & Artisan agree on the job price in Escrow Vault. No PDF receipt is issued during negotiation.\n"
            "• **Step 2 — Pay & Fund Escrow via Paystack:** Client pays the agreed price securely via Paystack in their local currency. Funds stay locked safely in LocalFix Escrow custody and the **Paystack-Verified Payment Receipt (PDF)** unlocks immediately.\n"
            f"• **Step 3 — Complete & Release:** Only the Client can tap **Confirm Complete & Release Funds**. LocalFix keeps **{fee_pct:.1f}%** for Escrow protection and credits **{100.0 - fee_pct:.1f}%** straight to the Artisan's withdrawable Wallet (plus unlocks the **Final Completion Receipt PDF**!)."
        )
    elif any(w in q for w in ('withdraw', 'wallet', 'coin', 'payout', 'game', 'win', 'earn', 'cash out', 'bank', 'paypal', 'mobile money', 'topup', 'top up', 'buy coin', 'pin')):
        answer = (
            f"💸 **Coins, Paid Live Gifts & Bank Withdrawals ({currency}):**\n"
            "• **Zero Free Coins:** Users buy coins via **Paystack** in 20+ regional currencies (NGN, USD, GBP, EUR, GHS, KES, ZAR, etc.) — tap **Buy Coins 🪙** in Live.\n"
            "• **TikTok-Style 70/30 Split:** Streamers earn **70%** of every Fix Gift value into their Wallet (100 coins = $1.00 USD), and LocalFix keeps **30%**.\n"
            "• **Withdraw to Bank:** Open your Wallet → select your bank & verify account name → enter your **4-Digit Withdrawal Security PIN** to cash out!"
        )
    elif any(w in q for w in ('live', 'stream', '4 player', 'multiplayer', 'pk', 'battle', 'voice group', 'joint video', 'mute', 'fixer group', 'gift', 'invite')):
        answer = (
            "🔴 **LocalFix LIVE, 4-Player Joint Video & 24 Animated Fix Gifts:**\n"
            "• Choose **Solo Live**, **Joint Video (4-way grid + PK Battle)**, or **Voice Group Call** by Fixer Group.\n"
            "• **24 Paid Animated Fix Gifts** (10 to 50,000 coins), each with its own unique sound jingle and celebration animation.\n"
            "• If your coin balance is too low when tapping a gift, the app takes you straight to **Buy Coins** via Paystack."
        )
    elif any(w in q for w in ('website', 'web', 'browser', 'desktop', 'link', 'sync')):
        answer = (
            "🌐 **LocalFix Website & Mobile App Together:**\n"
            "• The **LocalFix Website** lets clients, homeowners, and businesses browse artisans, view profiles, use LocalFix AI diagnostics, book services, fund Escrow, track live dispatch, resolve disputes, and download the Mobile App.\n"
            "• The **LocalFix Mobile App** adds live GPS Nearby/Worldwide Map, 4-player Live Streams with paid Fix Gifts, Watch Repair Reels, Voice/Video Calls with ringtones, Marketplace tool rentals, and instant Escrow Vault management."
        )
    elif any(w in q for w in ('search', 'find', 'filter', 'look for')):
        answer = (
            "🔍 **How to Search Fixers, Users & Videos:**\n"
            "• Tap the **Search icon (🔍)** in the top bar (or use Search on the Website) to find fixers by name, trade, city, or repair video — and tap **Book** or **View Profile** in 1 tap."
        )
    elif any(w in q for w in ('profile', 'grid', 'bio', 'follower', 'follow', 'about', 'view profile', 'comment')):
        answer = (
            "👤 **Profiles, 4-Column Video Grid & Past Video Comments:**\n"
            "• Tap **any user's photo or name anywhere** on the App or Website to open their full Facebook-style profile.\n"
            "• View their online status, trade, city, verified badge, **Book / Chat / Follow** buttons, and a **4-column grid** of all their past videos — tap any past video to read & post **Likes and Comments**!"
        )
    elif any(w in q for w in ('delete', 'remove', 'upload', 'reel', 'watch', 'video', 'post')):
        answer = (
            "🎬 **Uploading & Deleting Repair Videos (Cloudinary Fast CDN):**\n"
            "• Tap **+** or **Share Video / Photo** on Home to upload real repair clips (stored fast on Cloudinary CDN).\n"
            "• Deleting your video on **Home** automatically deletes it from **Watch** too (and vice versa)."
        )
    elif any(w in q for w in ('market', 'marketplace', 'buy', 'sell', 'rent', 'tool', 'equipment', 'listing')):
        answer = (
            "🛠️ **LocalFix Marketplace (Regional Pricing):**\n"
            "• Buy, sell, or rent repair tools and equipment in your local regional currency with Escrow deposit protection."
        )
    elif any(w in q for w in ('lock', 'ban', 'warning', 'block', 'policy', 'post rejected', 'non-fix', 'not about fix')):
        answer = (
            "🛡️ **LocalFix Fixes-Only Policy:**\n"
            "• Only real repairs, installations, tools, and trade work are allowed. Strike 1 = warning, Strike 2 = 7-day lock, Strike 3+ = 30-day lock."
        )
    elif any(w in q for w in ('badge', 'verify', 'verified', 'kyc', 'premium', 'subscription', 'paystack')):
        answer = (
            "✅ **AI KYC Verification & Verified Badges:**\n"
            "• Go to **Menu → Profile → Verify Identity (KYC)**, upload your Government ID & selfie ($5 local currency fee).\n"
            "• LocalFix AI pre-scores your submission for fast Admin approval so you earn the trusted **Verified Badge**!"
        )
    elif any(w in q for w in ('gps', 'location', 'track', 'team', 'employee', 'employer', 'map', 'nearby', 'worldwide', 'where')):
        answer = (
            f"📍 **Nearby & Worldwide Live GPS Map ({total_pros} fixers registered):**\n"
            "• Open **Nearby / GPS** and switch between **Nearby Map** and **Worldwide** — use **Full Map** for a wide view, and your location & currency auto-update as you move!"
        )
    elif any(w in q for w in ('call', 'audio', 'video call', 'chat', 'message', 'voice note', 'echo', 'ring')):
        answer = (
            "📞 **Chat & Live Voice/Video Calls:**\n"
            "• Your Chat list cleanly shows only people you have chatted with.\n"
            "• Enjoy 2-way WebRTC voice & video calls with echo cancellation, custom ringtones, full-screen incoming call alerts, voice notes, and media sharing."
        )
    elif any(w in q for w in ('solar', 'inverter', 'electric', 'wiring', 'breaker', 'light', 'socket', 'power', 'spark')):
        answer = (
            f"⚡ **Electrical & Solar Fix Guide ({city}):**\n"
            "• **Safety First:** Turn off the main breaker before touching any socket, wire, or inverter terminal.\n"
            "• **Troubleshooting:** Frequent breaker trips = overloaded circuit or short; inverter not charging = check AC input breaker, fuse, or sulfated battery terminals.\n"
            "• **Typical Cost:** Socket/breaker fix ~$20–$60; inverter/solar servicing ~$45–$150+ (in local currency)."
        )
    elif any(w in q for w in ('plumb', 'pipe', 'leak', 'water', 'toilet', 'sink', 'tap', 'drain', 'pump', 'borehole')):
        answer = (
            f"🔧 **Plumbing & Leak Repair Guide ({city}):**\n"
            "• **Immediate Step:** Close the nearest shut-off valve or main water supply right away.\n"
            "• **Troubleshooting:** Dripping tap = worn cartridge/washer; under-sink leak = loose P-trap seal; weak water pressure = clogged aerator or failing booster pump.\n"
            "• **Typical Cost:** Tap/leak fix ~$15–$50; pipe/pump replacement ~$45–$140."
        )
    elif any(w in q for w in ('ac', 'hvac', 'aircon', 'air condition', 'cooling', 'fridge', 'freezer', 'refrigerator', 'compressor')):
        answer = (
            f"❄️ **AC, Fridge & Cooling Repair Guide ({city}):**\n"
            "• **Not Cooling:** Wash clogged indoor air filters, confirm remote is on *Cool*, and check if the outdoor condenser fan/compressor starts.\n"
            "• **Water Leaking Inside:** Blocked condensate drain pipe — flush with clean water.\n"
            "• **Typical Cost:** Servicing & coil wash ~$20–$55; gas top-up or capacitor replacement ~$40–$120."
        )
    elif any(w in q for w in ('car', 'auto', 'mechanic', 'engine', 'brake', 'battery', 'generator', 'gen ', 'tyre', 'tire')):
        answer = (
            f"🚗 **Auto Mechanic & Generator Repair Guide ({city}):**\n"
            "• **Won't Start:** Check battery terminals/voltage, fuel supply, spark plug, and oil-level cutoff sensor.\n"
            "• **Overheating / Knocking:** Shut off immediately to prevent engine damage — inspect coolant, radiator fan, and oil.\n"
            "• **Tip:** Upload a 10-second clip of the engine sound on LocalFix Home so mechanics can quote you accurately!"
        )
    elif any(w in q for w in ('phone', 'iphone', 'android', 'screen', 'laptop', 'computer', 'pc', 'tv', 'electronics', 'charging')):
        answer = (
            f"📱 **Phone, Laptop & Electronics Fix Guide ({city}):**\n"
            "• **Not Charging:** Clean lint from the charging port gently and test with a known-good cable/adapter before replacing the charging IC.\n"
            "• **Cracked Screen / Liquid Spill:** Power off immediately (do NOT plug in or shake) and book a certified tech to prevent motherboard corrosion.\n"
            "• **Typical Cost:** Charging port/battery ~$15–$45; screen replacement varies by model."
        )
    elif any(w in q for w in ('wood', 'door', 'furniture', 'roof', 'ceiling', 'carpent', 'paint', 'wall', 'weld', 'gate', 'tile', 'mason', 'lock', 'washing machine', 'microwave', 'appliance')):
        answer = (
            f"🧰 **Home, Carpentry, Welding, Painting & Appliance Fix Guide ({city}):**\n"
            "• Take 2 clear photos or a 10-second video of the damaged area (door hinge, gate weld, roof leak, wall crack, or appliance fault).\n"
            "• Share measurements or appliance model number when booking so your LocalFix artisan brings the exact replacement parts.\n"
            "• Always lock payment in **LocalFix Escrow (Paystack)** so funds are only released when you inspect and approve the completed work!"
        )
    elif recommended_users:
        answer = (
            f"🔎 **Here are real LocalFix users & artisans I found for you ({city}):**\n"
            "Tap any recommended user below to **View their Profile**, check their past repair videos & reviews, or **Book** them with Paystack Escrow protection!"
        )
    else:
        answer = (
            f"👋 Hi {user_name}! I'm **LocalFix AI** — your complete expert for **all repairs/fixes**, **recommending real users on the app**, and **everything about the LocalFix Mobile App & Website** ({total_pros} artisans, {total_users} members, {total_posts} live fix posts).\n\n"
            "Try asking me:\n"
            "• *\"Recommend a plumber or electrician near me\"*\n"
            "• *\"My AC is blowing warm air — how do I fix it?\"*\n"
            "• *\"How does the 5% Escrow & Paystack PDF receipt work?\"*\n"
            "• *\"How do I buy coins, go Live, or withdraw to my bank?\"*"
        )

    if recommended_users and 'Recommended LocalFix' not in answer:
        rec_lines = ['\n\n👷 **Recommended LocalFix Users:**']
        for u in recommended_users[:4]:
            v = ' ✅' if u['is_verified'] else ''
            rec_lines.append(f"• **{u['name']}**{v} — {u['trade']} ({u['city']})")
        rec_lines.append('Tap any card below to **View Profile** or **Book** directly!')
        answer = answer + '\n'.join(rec_lines)

    return Response({
        'success': True,
        'answer': answer,
        'engine': 'localfix_expert_ai',
        'ai_debug': ai_debug,
        'recommended_users': recommended_users,
    })
