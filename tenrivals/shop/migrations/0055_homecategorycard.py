from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('shop', '0054_salesorder_status_workflow'),
    ]

    operations = [
        migrations.CreateModel(
            name='HomeCategoryCard',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('code', models.CharField(max_length=32, unique=True)),
                ('image', models.ImageField(blank=True, upload_to='shop/home_categories/')),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'verbose_name': 'Home category card',
                'verbose_name_plural': 'Home category cards',
            },
        ),
    ]
