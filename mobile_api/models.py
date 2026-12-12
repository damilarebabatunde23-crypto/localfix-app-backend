from django.db import models


class UserProfile(models.Model):
    ROLE_CHOICES = [
        ('Customer', 'Customer'),
        ('Artisan', 'Artisan'),
    ]

    name = models.CharField(max_length=120, default='LocalFix User')
    handle = models.CharField(max_length=60, blank=True, default='')
    email = models.EmailField(unique=True)
    password_hash = models.CharField(max_length=256, blank=True, default='')
    auth_provider = models.CharField(max_length=20, default='email')
    google_id = models.CharField(max_length=128, blank=True, default='')
    phone = models.CharField(max_length=32, blank=True, default='')
    bio = models.TextField(
        blank=True,
        default='Connecting with verified global artisans for home, solar, and smart repair projects.',
    )
    trade = models.CharField(max_length=120, blank=True, default='Verified Member')
    city = models.CharField(max_length=160, blank=True, default='')
    exact_address = models.TextField(blank=True, default='')
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    gps_accuracy = models.FloatField(null=True, blank=True)
    location_updated_at = models.DateTimeField(null=True, blank=True)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='Customer')
    avatar_url = models.TextField(blank=True, default='')
    country_code = models.CharField(max_length=8, default='US')
    currency_code = models.CharField(max_length=8, default='USD')
    language = models.CharField(max_length=40, default='English (Global)')
    spoken_languages = models.JSONField(default=list, blank=True)
    is_dark_mode = models.BooleanField(default=False)
    is_company_verified = models.BooleanField(default=False)
    verified_plan = models.CharField(max_length=20, blank=True, default='')
    verified_until = models.DateTimeField(null=True, blank=True)
    is_online = models.BooleanField(default=False)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    warning_count = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    lock_reason = models.TextField(blank=True, default='')
    wallet_coins = models.PositiveIntegerField(default=0)
    wallet_balance_usd = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    withdrawal_pin_hash = models.CharField(max_length=256, blank=True, default='')
    referral_code = models.CharField(max_length=24, blank=True, default='', db_index=True)
    referred_by = models.EmailField(blank=True, default='')
    referral_bonus_coins = models.PositiveIntegerField(default=0)
    kyc_status = models.CharField(max_length=20, blank=True, default='unverified')
    kyc_id_type = models.CharField(max_length=40, blank=True, default='')
    kyc_id_number = models.CharField(max_length=80, blank=True, default='')
    kyc_document_url = models.TextField(blank=True, default='')
    kyc_selfie_url = models.TextField(blank=True, default='')
    kyc_ai_score = models.PositiveIntegerField(default=0)
    kyc_ai_notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.name} <{self.email}> ({self.role})'


class LocationLog(models.Model):
    user = models.ForeignKey(UserProfile, related_name='location_logs', on_delete=models.CASCADE)
    email = models.EmailField(db_index=True)
    latitude = models.FloatField()
    longitude = models.FloatField()
    exact_address = models.TextField(blank=True, default='')
    city = models.CharField(max_length=160, blank=True, default='')
    country_code = models.CharField(max_length=8, blank=True, default='')
    accuracy = models.FloatField(null=True, blank=True)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-recorded_at']


class StoredMedia(models.Model):
    uuid_key = models.CharField(max_length=64, unique=True, db_index=True)
    filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120, default='application/octet-stream')
    data = models.BinaryField()
    size = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.uuid_key}/{self.filename} ({self.size} bytes)'


class FeedPost(models.Model):
    author_name = models.CharField(max_length=120)
    author_email = models.EmailField(blank=True, default='')
    author_avatar = models.TextField(blank=True, default='')
    badge_title = models.CharField(max_length=120, default='Verified Member')
    location = models.CharField(max_length=120, default='Global')
    text = models.TextField()
    image_url = models.TextField(blank=True, default='')
    video_url = models.TextField(blank=True, default='')
    is_video = models.BooleanField(default=False)
    escrow_usd = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    likes = models.PositiveIntegerField(default=0)
    comments_count = models.PositiveIntegerField(default=0)
    shares_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.author_name}: {self.text[:40]}'


class PostLike(models.Model):
    post = models.ForeignKey(FeedPost, related_name='like_records', on_delete=models.CASCADE)
    user_email = models.EmailField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('post', 'user_email')


class PostComment(models.Model):
    post = models.ForeignKey(FeedPost, related_name='comments', on_delete=models.CASCADE)
    parent = models.ForeignKey('self', null=True, blank=True, related_name='replies', on_delete=models.CASCADE)
    author_name = models.CharField(max_length=120)
    author_email = models.EmailField(blank=True, default='')
    author_avatar = models.TextField(blank=True, default='')
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class VideoReel(models.Model):
    creator_name = models.CharField(max_length=120)
    creator_email = models.EmailField(blank=True, default='')
    creator_avatar = models.TextField(blank=True, default='')
    trade_tag = models.CharField(max_length=60, default='VERIFIED PRO')
    title = models.CharField(max_length=160)
    caption = models.TextField(blank=True)
    thumbnail_url = models.TextField(blank=True, default='')
    video_url = models.TextField(blank=True, default='')
    location = models.CharField(max_length=120, blank=True, default='Global')
    price_usd = models.DecimalField(max_digits=10, decimal_places=2, default=45)
    direct_booking_enabled = models.BooleanField(default=True)
    escrow_protected = models.BooleanField(default=True)
    likes = models.PositiveIntegerField(default=0)
    comments_count = models.PositiveIntegerField(default=0)
    shares_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.title} by {self.creator_name}'


class ReelLike(models.Model):
    reel = models.ForeignKey(VideoReel, related_name='like_records', on_delete=models.CASCADE)
    user_email = models.EmailField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('reel', 'user_email')


class ReelComment(models.Model):
    reel = models.ForeignKey(VideoReel, related_name='comments', on_delete=models.CASCADE)
    parent = models.ForeignKey('self', null=True, blank=True, related_name='replies', on_delete=models.CASCADE)
    author_name = models.CharField(max_length=120)
    author_email = models.EmailField(blank=True, default='')
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class ChatMessage(models.Model):
    sender_email = models.EmailField()
    sender_name = models.CharField(max_length=120)
    receiver_email = models.EmailField()
    receiver_name = models.CharField(max_length=120)
    text = models.TextField(blank=True, default='')
    message_type = models.CharField(max_length=20, default='text')  # text, image, voice
    media_url = models.TextField(blank=True, default='')
    audio_duration_sec = models.PositiveIntegerField(default=0)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class NearbyArtisan(models.Model):
    name = models.CharField(max_length=120)
    profession = models.CharField(max_length=120)
    city = models.CharField(max_length=120)
    distance_km = models.FloatField(default=1.0)
    eta_minutes = models.PositiveIntegerField(default=10)
    rating = models.FloatField(default=4.9)
    hourly_rate_usd = models.DecimalField(max_digits=10, decimal_places=2, default=40)
    avatar_url = models.URLField(blank=True)
    is_online = models.BooleanField(default=True)


class EscrowContract(models.Model):
    title = models.CharField(max_length=160)
    artisan_name = models.CharField(max_length=120)
    amount_usd = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=40, default='In Escrow Custody')
    created_at = models.DateTimeField(auto_now_add=True)


class CallSession(models.Model):
    STATUS_CHOICES = [
        ('ringing', 'Ringing'),
        ('accepted', 'Accepted'),
        ('rejected', 'Rejected'),
        ('ended', 'Ended'),
    ]

    caller_email = models.EmailField(db_index=True)
    caller_name = models.CharField(max_length=120)
    caller_avatar = models.TextField(blank=True, default='')
    callee_email = models.EmailField(db_index=True)
    callee_name = models.CharField(max_length=120)
    callee_avatar = models.TextField(blank=True, default='')
    is_video = models.BooleanField(default=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ringing')
    offer_sdp = models.TextField(blank=True, default='')
    answer_sdp = models.TextField(blank=True, default='')
    caller_candidates = models.TextField(blank=True, default='[]')
    callee_candidates = models.TextField(blank=True, default='[]')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']


class UserStory(models.Model):
    author_email = models.EmailField(db_index=True)
    author_name = models.CharField(max_length=120)
    author_avatar = models.TextField(blank=True, default='')
    author_role = models.CharField(max_length=40, default='Member')
    media_url = models.TextField(blank=True, default='')
    is_video = models.BooleanField(default=False)
    caption = models.TextField(blank=True, default='')
    location = models.CharField(max_length=160, blank=True, default='')
    views_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ['-created_at']


class UserFollow(models.Model):
    follower_email = models.EmailField(db_index=True)
    following_email = models.EmailField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('follower_email', 'following_email')


class TeamMember(models.Model):
    employer_email = models.EmailField(db_index=True)
    employee_email = models.EmailField(db_index=True)
    label = models.CharField(max_length=80, blank=True, default='Team Employee')
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('employer_email', 'employee_email')
        ordering = ['-added_at']


class StoryView(models.Model):
    story = models.ForeignKey(UserStory, related_name='view_records', on_delete=models.CASCADE)
    viewer_email = models.EmailField(db_index=True)
    viewer_name = models.CharField(max_length=120)
    viewer_avatar = models.TextField(blank=True, default='')
    viewed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('story', 'viewer_email')
        ordering = ['-viewed_at']


class PaymentTransaction(models.Model):
    user_email = models.EmailField(db_index=True)
    plan = models.CharField(max_length=20)
    provider = models.CharField(max_length=20, default='paystack')
    reference = models.CharField(max_length=120, unique=True, db_index=True)
    amount_minor = models.PositiveIntegerField(default=0)
    currency = models.CharField(max_length=10, default='USD')
    status = models.CharField(max_length=20, default='pending')  # pending, paid, failed
    created_at = models.DateTimeField(auto_now_add=True)
    verified_at = models.DateTimeField(null=True, blank=True)


class ContentModerationLog(models.Model):
    user_email = models.EmailField(db_index=True)
    content_type = models.CharField(max_length=30)  # feed_post, video_reel, story
    caption = models.TextField(blank=True, default='')
    reason = models.TextField()
    action_taken = models.CharField(max_length=30)  # warning, locked_7_days, locked_30_days
    created_at = models.DateTimeField(auto_now_add=True)


class Notification(models.Model):
    recipient_email = models.EmailField(db_index=True)
    actor_email = models.EmailField(blank=True, default='')
    actor_name = models.CharField(max_length=120, default='LocalFix')
    actor_avatar = models.TextField(blank=True, default='')
    notif_type = models.CharField(max_length=30, default='general')
    title = models.CharField(max_length=160)
    body = models.TextField(blank=True, default='')
    ref_id = models.CharField(max_length=60, blank=True, default='')
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class LiveStreamSession(models.Model):
    host_email = models.EmailField(db_index=True)
    host_name = models.CharField(max_length=120)
    host_avatar = models.TextField(blank=True, default='')
    host_role = models.CharField(max_length=40, default='Member')
    host_trade = models.CharField(max_length=120, blank=True, default='Verified Member')
    host_city = models.CharField(max_length=160, blank=True, default='')
    title = models.CharField(max_length=160, default='Live Fix & Q&A')
    fixer_group = models.CharField(max_length=64, default='All Fixers')
    is_active = models.BooleanField(default=True, db_index=True)
    viewer_count = models.PositiveIntegerField(default=1)
    likes_count = models.PositiveIntegerField(default=0)
    shares_count = models.PositiveIntegerField(default=0)
    gift_coins = models.PositiveIntegerField(default=0)
    comments_json = models.TextField(blank=True, default='[]')
    events_json = models.TextField(blank=True, default='[]')
    cohost_mode = models.CharField(max_length=20, default='none')  # none, talk, battle
    room_mode = models.CharField(max_length=24, default='video')  # video, multiplayer, voice_stage
    cohost_email = models.EmailField(blank=True, default='')
    cohost_name = models.CharField(max_length=120, blank=True, default='')
    cohost_avatar = models.TextField(blank=True, default='')
    cohosts_json = models.TextField(blank=True, default='[]')
    battle_host_points = models.PositiveIntegerField(default=0)
    battle_guest_points = models.PositiveIntegerField(default=0)
    battle_ends_at = models.DateTimeField(null=True, blank=True)
    guest_requests_json = models.TextField(blank=True, default='[]')
    started_at = models.DateTimeField(auto_now_add=True)
    last_heartbeat_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']

    def __str__(self):
        return f'LIVE: {self.host_name} - {self.title} (active={self.is_active})'


class WithdrawalRequest(models.Model):
    user_email = models.EmailField(db_index=True)
    user_name = models.CharField(max_length=120, default='LocalFix User')
    amount_coins = models.PositiveIntegerField(default=0)
    amount_usd = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    payout_method = models.CharField(max_length=32, default='bank_transfer')  # bank_transfer, mobile_money, paypal
    bank_name = models.CharField(max_length=120, blank=True, default='')
    bank_code = models.CharField(max_length=32, blank=True, default='')
    account_number = models.CharField(max_length=80, blank=True, default='')
    account_name = models.CharField(max_length=120, blank=True, default='')
    status = models.CharField(max_length=24, default='pending')  # pending, processing, completed, rejected
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class CoinTopUp(models.Model):
    user_email = models.EmailField(db_index=True)
    coins = models.PositiveIntegerField(default=500)
    amount_usd = models.DecimalField(max_digits=10, decimal_places=2, default=5)
    provider = models.CharField(max_length=24, default='paystack')
    reference = models.CharField(max_length=120, unique=True, db_index=True)
    status = models.CharField(max_length=24, default='pending')  # pending, paid, failed
    created_at = models.DateTimeField(auto_now_add=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']


class ServiceBooking(models.Model):
    booking_code = models.CharField(max_length=32, unique=True, db_index=True)
    customer_email = models.EmailField(db_index=True)
    customer_name = models.CharField(max_length=120, default='Customer')
    artisan_email = models.EmailField(db_index=True)
    artisan_name = models.CharField(max_length=120, default='Artisan')
    artisan_trade = models.CharField(max_length=120, blank=True, default='Verified Fixer')
    service_description = models.TextField()
    location = models.CharField(max_length=180, blank=True, default='Global')
    schedule_slot = models.CharField(max_length=60, default='Today (Express)')
    budget_usd = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    client_agreed = models.BooleanField(default=True)
    artisan_agreed = models.BooleanField(default=False)
    negotiation_note = models.CharField(max_length=240, blank=True, default='')
    status = models.CharField(max_length=24, default='requested')  # requested, accepted, escrow_funded, completed, cancelled
    paystack_reference = models.CharField(max_length=120, blank=True, default='', db_index=True)
    escrow_paid = models.BooleanField(default=False)
    paid_currency = models.CharField(max_length=12, blank=True, default='USD')
    paid_amount_local = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    paid_at = models.DateTimeField(null=True, blank=True)
    rating = models.PositiveSmallIntegerField(null=True, blank=True)
    review_text = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']


class LiveViewerPeer(models.Model):
    stream = models.ForeignKey(LiveStreamSession, related_name='webrtc_peers', on_delete=models.CASCADE)
    viewer_id = models.CharField(max_length=80, db_index=True)
    viewer_email = models.EmailField(blank=True, default='')
    viewer_name = models.CharField(max_length=120, default='Viewer')
    offer_sdp = models.TextField(blank=True, default='')
    answer_sdp = models.TextField(blank=True, default='')
    viewer_candidates = models.TextField(blank=True, default='[]')
    host_candidates = models.TextField(blank=True, default='[]')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('stream', 'viewer_id')
        ordering = ['created_at']


class MarketplaceListing(models.Model):
    LISTING_TYPE_CHOICES = [
        ('sale', 'For Sale'),
        ('rent', 'For Rent'),
    ]

    seller_email = models.EmailField(db_index=True)
    seller_name = models.CharField(max_length=120)
    seller_avatar = models.TextField(blank=True, default='')
    seller_role = models.CharField(max_length=40, default='Member')
    listing_type = models.CharField(max_length=20, choices=LISTING_TYPE_CHOICES, default='sale', db_index=True)
    title = models.CharField(max_length=160)
    description = models.TextField(blank=True, default='')
    category = models.CharField(max_length=60, default='Power Tools')
    condition = models.CharField(max_length=40, default='Good')
    price_usd = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    rent_unit = models.CharField(max_length=20, blank=True, default='day')  # hour, day, week
    deposit_usd = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    location = models.CharField(max_length=160, blank=True, default='Global')
    image_url = models.TextField(blank=True, default='')
    is_available = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'[{self.listing_type.upper()}] {self.title} by {self.seller_name}'
