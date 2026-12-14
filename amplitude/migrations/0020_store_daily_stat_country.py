from django.db import migrations, models


class Migration(migrations.Migration):
    """Store figures get a country: the rows saved so far are the all-countries totals, so they take 'all'.

    Kazakhstan and Uzbekistan rows are added by the next store sync (`sync_store_stats --since ...` fills history).
    """

    dependencies = [
        ('amplitude', '0019_app_store_redownloads_from_analytics'),
    ]

    operations = [
        migrations.AddField(
            model_name='storedailystat',
            name='country',
            field=models.CharField(
                choices=[('all', 'Все страны'), ('kz', 'Казахстан'), ('uz', 'Узбекистан')],
                default='all',
                max_length=8,
                verbose_name='Страна магазина',
            ),
        ),
        migrations.RemoveConstraint(
            model_name='storedailystat',
            name='uniq_store_daily_stat',
        ),
        migrations.AddConstraint(
            model_name='storedailystat',
            constraint=models.UniqueConstraint(fields=('store', 'date', 'country'), name='uniq_store_daily_stat'),
        ),
    ]
