from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('amplitude', '0015_alter_allowedemployeepageaccess_page'),
    ]

    operations = [
        migrations.CreateModel(
            name='MobileRegistration',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('mobile_user_id', models.PositiveBigIntegerField(unique=True, verbose_name='ID пользователя в приложении')),
                ('phone_normalized', models.CharField(db_index=True, max_length=32, verbose_name='Телефон (normalized)')),
                ('country', models.CharField(choices=[('KZ', 'Казахстан'), ('UZ', 'Узбекистан'), ('OTHER', 'Другая')], max_length=8, verbose_name='Страна')),
                ('registered_at', models.DateTimeField(verbose_name='Время регистрации')),
                ('registered_date', models.DateField(db_index=True, verbose_name='Дата регистрации (местная)')),
                ('synced_at', models.DateTimeField(auto_now_add=True, verbose_name='Загружено')),
            ],
            options={
                'verbose_name': 'Регистрация в приложении',
                'verbose_name_plural': 'Регистрации в приложении',
                'ordering': ('mobile_user_id',),
            },
        ),
    ]
