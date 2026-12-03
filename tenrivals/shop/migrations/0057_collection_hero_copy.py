import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('shop', '0056_home_hero_headline_from_storefront'),
    ]

    operations = [
        migrations.AddField(
            model_name='productcollection',
            name='hero_heading',
            field=models.TextField(
                blank=True,
                help_text=(
                    'Bold heading over the banner. A line break starts a second line. '
                    'Shown in uppercase. Leave empty to hide.'
                ),
            ),
        ),
        migrations.AddField(
            model_name='productcollection',
            name='hero_subheading',
            field=models.TextField(
                blank=True,
                help_text=(
                    'Lighter line under the hero heading, in sentence case. '
                    'Leave empty to hide.'
                ),
            ),
        ),
        migrations.AlterField(
            model_name='productcollection',
            name='banner_image',
            field=models.FileField(
                blank=True,
                help_text=(
                    'Photo only — do not bake text into the file. Heading and subheading '
                    'are drawn on top. Raster (PNG/JPEG/WebP) or SVG. Recommended raster '
                    'size: 1600x560 px (wide banner).'
                ),
                null=True,
                upload_to='shop/collections/',
                validators=[
                    django.core.validators.FileExtensionValidator(
                        allowed_extensions=('png', 'jpg', 'jpeg', 'webp', 'svg'),
                    ),
                ],
            ),
        ),
    ]
