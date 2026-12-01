from django.db import migrations, models


def seed_visible_headline(apps, schema_editor):
    """Replace the unused default so the public hero keeps its current title until staff edits it."""
    HomeHeroContent = apps.get_model('shop', 'HomeHeroContent')
    row = HomeHeroContent.objects.filter(pk=1).first()
    if row is None:
        return
    if (row.headline or '').strip() != 'The Line for Your Growth':
        return
    row.headline = 'Get a grip'
    if not (row.headline_ru or '').strip():
        row.headline_ru = 'Все в твоих руках'
    if not (row.headline_ka or '').strip():
        row.headline_ka = 'აიღე გრიპი'
    row.save(update_fields=['headline', 'headline_ru', 'headline_ka'])


def unseed_visible_headline(apps, schema_editor):
    HomeHeroContent = apps.get_model('shop', 'HomeHeroContent')
    row = HomeHeroContent.objects.filter(pk=1).first()
    if row is None:
        return
    if (row.headline or '').strip() != 'Get a grip':
        return
    row.headline = 'The Line for Your Growth'
    if (row.headline_ru or '').strip() == 'Все в твоих руках':
        row.headline_ru = ''
    if (row.headline_ka or '').strip() == 'აიღე გრიპი':
        row.headline_ka = ''
    row.save(update_fields=['headline', 'headline_ru', 'headline_ka'])


class Migration(migrations.Migration):

    dependencies = [
        ('shop', '0055_homecategorycard'),
    ]

    operations = [
        migrations.AlterField(
            model_name='homeherocontent',
            name='headline',
            field=models.TextField(
                default='Get a grip',
                help_text='Use a line break for a second line, e.g. before “Your Growth”.',
            ),
        ),
        migrations.RunPython(seed_visible_headline, unseed_visible_headline),
    ]
