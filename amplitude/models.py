from django.db import models


class MobileSession(models.Model):
    date = models.DateField(db_index=True, verbose_name='Дата')
    event_time = models.DateTimeField(db_index=True, verbose_name='Время события')
    event_type = models.CharField(max_length=255, blank=True, verbose_name='Тип события')
    user_id = models.CharField(max_length=255, blank=True, verbose_name='ID пользователя')
    device_id = models.CharField(max_length=255, db_index=True, verbose_name='ID устройства')
    phone_number = models.CharField(max_length=64, blank=True, verbose_name='Номер телефона')
    platform = models.CharField(max_length=64, blank=True, verbose_name='Платформа')
    device_brand = models.CharField(max_length=128, blank=True, verbose_name='Бренд устройства')
    device_manufacturer = models.CharField(max_length=128, blank=True, verbose_name='Производитель устройства')
    device_model = models.CharField(max_length=128, blank=True, verbose_name='Модель устройства')
    insert_id = models.CharField(max_length=255, blank=True, verbose_name='Insert ID')
    dedupe_key = models.CharField(max_length=64, unique=True, verbose_name='Ключ дедупликации')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')

    class Meta:
        ordering = ('-event_time',)
        verbose_name = 'Сессия мобильного события'
        verbose_name_plural = 'Сессии мобильных событий'


class DailyDeviceActivity(models.Model):
    date = models.DateField(db_index=True, verbose_name='Дата')
    user_id = models.CharField(max_length=255, blank=True, verbose_name='ID пользователя')
    device_id = models.CharField(max_length=255, db_index=True, verbose_name='ID устройства')
    phone_number = models.CharField(max_length=64, blank=True, verbose_name='Номер телефона')
    platform = models.CharField(max_length=64, blank=True, verbose_name='Платформа')
    device_brand = models.CharField(max_length=128, blank=True, verbose_name='Бренд устройства')
    device_manufacturer = models.CharField(max_length=128, blank=True, verbose_name='Производитель устройства')
    device_model = models.CharField(max_length=128, blank=True, verbose_name='Модель устройства')
    visits_count = models.PositiveIntegerField(default=0, verbose_name='Количество визитов')
    first_seen = models.DateTimeField(null=True, blank=True, verbose_name='Первый визит')
    last_seen = models.DateTimeField(null=True, blank=True, verbose_name='Последний визит')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('date', 'device_id'), name='uniq_daily_activity_per_device'),
        ]
        ordering = ('-last_seen',)
        verbose_name = 'Дневная активность устройства'
        verbose_name_plural = 'Дневная активность устройств'


class DeviceVisitTime(models.Model):
    daily_activity = models.ForeignKey(
        DailyDeviceActivity,
        on_delete=models.CASCADE,
        related_name='visit_records',
        verbose_name='Дневная активность',
    )
    event_time = models.DateTimeField(db_index=True, verbose_name='Время визита')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('daily_activity', 'event_time'), name='uniq_visit_time_per_activity'),
        ]
        ordering = ('event_time',)
        verbose_name = 'Время визита устройства'
        verbose_name_plural = 'Времена визитов устройств'


class AmplitudeSyncSchedule(models.Model):
    enabled = models.BooleanField(default=True, verbose_name='Включено')
    last_run_at = models.DateTimeField(null=True, blank=True, verbose_name='Последний запуск (время)')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        verbose_name = 'Amplitude Sync Schedule'
        verbose_name_plural = 'Amplitude Sync Schedules'

    def __str__(self) -> str:
        return f'Hourly sync (enabled={self.enabled})'


class BigDataVisit(models.Model):
    bigdata_visit_id = models.CharField(max_length=128, unique=True, db_index=True, verbose_name='ID визита BigData')
    guest_phone_raw = models.CharField(max_length=64, blank=True, verbose_name='Телефон (raw)')
    guest_phone_normalized = models.CharField(max_length=64, db_index=True, blank=True, verbose_name='Телефон (normalized)')
    time_create = models.DateTimeField(db_index=True, verbose_name='Время визита')
    payload = models.JSONField(default=dict, blank=True, verbose_name='Сырой ответ BigData')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        ordering = ('-time_create',)
        indexes = [
            models.Index(fields=('guest_phone_normalized', 'time_create'), name='idx_bigdata_phone_time'),
        ]
        verbose_name = 'Визит BigData'
        verbose_name_plural = 'Визиты BigData'

    def __str__(self) -> str:
        return f'{self.bigdata_visit_id} | {self.guest_phone_normalized} | {self.time_create}'


class BigDataPhoneDaySyncState(models.Model):
    phone_normalized = models.CharField(max_length=64, db_index=True, verbose_name='Телефон (normalized)')
    date = models.DateField(db_index=True, verbose_name='Дата')
    result_count = models.PositiveIntegerField(default=0, verbose_name='Количество визитов за день')
    synced_at = models.DateTimeField(auto_now=True, verbose_name='Синхронизировано в')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('phone_normalized', 'date'), name='uniq_bigdata_phone_day_sync_state'),
        ]
        indexes = [
            models.Index(fields=('date', 'phone_normalized'), name='idx_bigdata_sync_day_phone'),
        ]
        verbose_name = 'Статус синка BigData (телефон/день)'
        verbose_name_plural = 'Статусы синка BigData (телефон/день)'

    def __str__(self) -> str:
        return f'{self.phone_normalized} | {self.date} | {self.result_count}'


class EmployeePortalPage(models.TextChoices):
    ANALYTICS = 'analytics', 'Аналитика'
    BONUS_TRANSACTIONS = 'bonus-transactions', 'Транзакция бонусов'
    COUPON_DISPATCH = 'coupon-dispatch', 'Отправка купонов'
    PUSH_DISPATCH = 'push-dispatch', 'Отправка пушей'
    BLACKLIST = 'blacklist', 'Черный список'
    GUEST_PROFILE = 'guest-profile', 'Профиль гостя'
    EMPLOYEE_DISCOUNT_CHECK = 'employee-discount-check', 'Проверка скидки сотрудника'


class AllowedEmployeePageAccess(models.Model):
    page = models.CharField(max_length=64, choices=EmployeePortalPage.choices, db_index=True, verbose_name='Раздел портала')
    position_guid = models.CharField(max_length=64, db_index=True, verbose_name='GUID позиции')
    is_active = models.BooleanField(default=True, verbose_name='Доступ активен')
    note = models.CharField(max_length=255, blank=True, verbose_name='Комментарий')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('page', 'position_guid'), name='uniq_allowed_employee_page_access'),
        ]
        ordering = ('page', 'position_guid')
        verbose_name = 'Доступ к разделу по позиции'
        verbose_name_plural = 'Доступы к разделам по позициям'

    def __str__(self) -> str:
        return f'{self.page} -> {self.position_guid} (active={self.is_active})'


class UserEmployeeBinding(models.Model):
    user = models.OneToOneField('auth.User', on_delete=models.CASCADE, related_name='employee_binding', verbose_name='Пользователь')
    iin = models.CharField(max_length=12, unique=True, db_index=True, verbose_name='ИИН')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        verbose_name = 'Привязка пользователя к сотруднику'
        verbose_name_plural = 'Привязки пользователей к сотрудникам'

    def __str__(self) -> str:
        return f'{self.user.username} -> {self.iin}'


class LocationPresenceStatsCache(models.Model):
    start_date = models.DateField(db_index=True, verbose_name='Начальная дата')
    end_date = models.DateField(db_index=True, verbose_name='Конечная дата')
    window_hours = models.PositiveIntegerField(default=24, db_index=True, verbose_name='Окно, часы')
    payload = models.JSONField(default=dict, blank=True, verbose_name='Результат расчета')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=('start_date', 'end_date', 'window_hours'),
                name='uniq_location_presence_stats_cache_key',
            ),
        ]
        ordering = ('-updated_at',)
        verbose_name = 'Кэш статистики присутствия'
        verbose_name_plural = 'Кэш статистики присутствия'

    def __str__(self) -> str:
        return f'{self.start_date}..{self.end_date} ({self.window_hours}h)'


class MobileRegistration(models.Model):
    """Registration in the mobile app, copied from the app backend."""

    class Country(models.TextChoices):
        KZ = 'KZ', 'Казахстан'
        UZ = 'UZ', 'Узбекистан'
        OTHER = 'OTHER', 'Другая'

    mobile_user_id = models.PositiveBigIntegerField(unique=True, verbose_name='ID пользователя в приложении')
    phone_normalized = models.CharField(max_length=32, db_index=True, verbose_name='Телефон (normalized)')
    country = models.CharField(max_length=8, choices=Country.choices, verbose_name='Страна')
    registered_at = models.DateTimeField(verbose_name='Время регистрации')
    registered_date = models.DateField(db_index=True, verbose_name='Дата регистрации (местная)')
    registration_device_id = models.CharField(max_length=255, blank=True, default='', verbose_name='ID устройства регистрации')
    synced_at = models.DateTimeField(auto_now_add=True, verbose_name='Загружено')

    class Meta:
        ordering = ('mobile_user_id',)
        verbose_name = 'Регистрация в приложении'
        verbose_name_plural = 'Регистрации в приложении'

    def __str__(self) -> str:
        return f'{self.mobile_user_id} | {self.phone_normalized} | {self.registered_date}'


class PhoneActivity(models.Model):
    """Latest local day with any Amplitude event for a phone number."""

    phone_normalized = models.CharField(max_length=32, unique=True, verbose_name='Телефон (normalized)')
    last_active_date = models.DateField(verbose_name='Последний день с событием')

    class Meta:
        verbose_name = 'Активность номера'
        verbose_name_plural = 'Активность номеров'

    def __str__(self) -> str:
        return f'{self.phone_normalized} | {self.last_active_date}'


class PhoneActivityCursor(models.Model):
    """Single row: first UTC hour of Amplitude data not yet merged into PhoneActivity."""

    synced_through = models.DateTimeField(verbose_name='Загружено до (UTC)')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        verbose_name = 'Курсор загрузки активности'
        verbose_name_plural = 'Курсор загрузки активности'


class StoreDailyStat(models.Model):
    """Downloads and deletions of the mobile app in an app store for one day, copied from the store's reports.

    A field stays empty (None) until the store has published that figure for the day; zero means "reported as zero".
    Every store and day has a row for all countries (the figures of the store's own console) and one row each for
    Kazakhstan and Uzbekistan, the country of the store the app was downloaded from. Other countries are only in the
    all-countries row, so the two countries together are a little less than all.
    """

    class Store(models.TextChoices):
        APP_STORE = 'app_store', 'App Store'
        GOOGLE_PLAY = 'google_play', 'Google Play'

    class Country(models.TextChoices):
        ALL = 'all', 'Все страны'
        KZ = 'kz', 'Казахстан'
        UZ = 'uz', 'Узбекистан'

    store = models.CharField(max_length=16, choices=Store.choices, verbose_name='Магазин')
    country = models.CharField(max_length=8, choices=Country.choices, default=Country.ALL, verbose_name='Страна магазина')
    date = models.DateField(verbose_name='Дата')
    downloads = models.IntegerField(null=True, blank=True, verbose_name='Первые скачивания')
    # App Store only, from the analytics report «App Downloads»: repeat downloads without restores, as in the console.
    # Empty means that report has not covered the day (the sales report cannot tell redownloads from restores).
    redownloads = models.IntegerField(null=True, blank=True, verbose_name='Повторные скачивания')
    deletions = models.IntegerField(null=True, blank=True, verbose_name='Удаления')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('store', 'date', 'country'), name='uniq_store_daily_stat'),
        ]
        indexes = [
            models.Index(fields=('date',), name='idx_store_daily_stat_date'),
        ]
        ordering = ('-date', 'store')
        verbose_name = 'Скачивания и удаления за день'
        verbose_name_plural = 'Скачивания и удаления по дням'

    def __str__(self) -> str:
        return f'{self.store} | {self.country} | {self.date} | {self.downloads} / {self.redownloads} / {self.deletions}'
