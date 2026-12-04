import unicodedata

from django.db import migrations, models


def normalize_search_text(value):
    normalized = unicodedata.normalize('NFKD', value or '').casefold()
    return ''.join(character for character in normalized if character.isalnum())


def populate_search_keys(apps, schema_editor):
    Product = apps.get_model('marketplace', 'Product')
    batch = []
    for product in Product.objects.only('pk', 'name').iterator():
        product.search_key = normalize_search_text(product.name)
        batch.append(product)
        if len(batch) == 500:
            Product.objects.bulk_update(batch, ['search_key'], batch_size=500)
            batch.clear()
    if batch:
        Product.objects.bulk_update(batch, ['search_key'], batch_size=500)


def create_trigram_index(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS marketplace_product_search_key_trgm_idx '
            'ON marketplace_product USING gin (search_key gin_trgm_ops)'
        )


def drop_trigram_index(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        with schema_editor.connection.cursor() as cursor:
            cursor.execute('DROP INDEX IF EXISTS marketplace_product_search_key_trgm_idx')


class Migration(migrations.Migration):

    dependencies = [
        ('marketplace', '0023_storeconfig_ghost_stock_enabled'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='search_key',
            field=models.CharField(blank=True, editable=False, max_length=255),
        ),
        migrations.RunPython(populate_search_keys, migrations.RunPython.noop),
        migrations.RunPython(create_trigram_index, drop_trigram_index),
    ]
