from django.db import migrations


def forget_sales_redownloads(apps, schema_editor):
    """The saved App Store redownloads came from the sales report, which adds restores to them.

    The App Store Connect console shows redownloads without restores, so the old figures are dropped: the analytics
    report fills the days it covers again, and the other days show no figure instead of a different one.
    """
    StoreDailyStat = apps.get_model('amplitude', 'StoreDailyStat')
    StoreDailyStat.objects.filter(store='app_store').update(redownloads=None)


class Migration(migrations.Migration):

    dependencies = [
        ('amplitude', '0018_store_daily_stat'),
    ]

    operations = [
        migrations.RunPython(forget_sales_redownloads, migrations.RunPython.noop),
    ]
