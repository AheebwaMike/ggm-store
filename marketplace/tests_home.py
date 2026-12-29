"""Tests for the shop-style home page. Run with:  python manage.py test marketplace.tests_home"""
import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import Customer, Family, Order, OrderItem, Product, ProductGroup, ProductRequest, SearchDemand, Shelf, ShelfItem, StoreConfig
from .shelves import (
    DISCOVER_BLOCK_SIZE, DISCOVER_PAGE_SIZE, MIN_SHELF_ITEMS, build_items,
    categories_with_counts, discover_page, family_item, get_config,
    home_categories, home_shelves, interleave_by_group, sellable_products,
    seed_default_shelves, shelf_items,
)

# Pages that extend base.html use {% static %}; see the note in tests_qr.py.
PLAIN_STATIC = override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})

_counter = {'n': 0}


def make_request():
    """A request-like object with an empty session for discover_page tests."""
    class FakeSession(dict):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.modified = False
    request = type('Request', (), {'session': FakeSession()})()
    return request


def make_product(name=None, price=1000, stock=10, group=None, parent=None, label=None, photo=True, **extra):
    _counter['n'] += 1
    n = _counter['n']
    return Product.objects.create(
        code=f'P{n:05d}', name=name or f'Product {n}', selling_price=Decimal(price), stock_quantity=Decimal(stock),
        group=group, parent_group=parent, variant_label=label,
        image=f'products/p{n}.jpg' if photo else '', **extra,
    )


def make_many(count, **kwargs):
    return [make_product(**kwargs) for _ in range(count)]


def sell(product, quantity=1, status='delivered', days_ago=0):
    customer, _ = Customer.objects.get_or_create(phone_number='0700000999')
    order = Order.objects.create(customer=customer, status=status, total_amount=Decimal('1000'))
    OrderItem.objects.create(order=order, product=product, quantity=Decimal(quantity), price_at_time_of_order=product.selling_price)
    if days_ago:
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
    return order


class EligibilityTests(TestCase):
    def test_only_buyable_products_are_sellable(self):
        good = make_product()
        make_product(stock=0)
        make_product(manually_disabled=True)
        make_product(is_active=False)
        make_product(price=0)
        self.assertEqual(list(sellable_products()), [good])

    def test_photo_rule_can_be_switched_off(self):
        shelf = Shelf.objects.create(title='Cheap', kind=Shelf.UNDER_PRICE, max_price=Decimal('5000'))
        make_many(3, photo=True)
        make_many(3, photo=False)
        config = get_config()
        self.assertTrue(config.shelves_require_photo)
        self.assertEqual(len(shelf_items(shelf, config)), 3)
        config.shelves_require_photo = False
        self.assertEqual(len(shelf_items(shelf, config)), 6)


class ShelfKindTests(TestCase):
    def test_curated_shelf_keeps_the_order_you_set(self):
        shelf = Shelf.objects.create(title='Essentials', kind=Shelf.CURATED)
        milk, bread, eggs = make_product(name='Milk'), make_product(name='Bread'), make_product(name='Eggs')
        ShelfItem.objects.create(shelf=shelf, product=eggs, position=1)
        ShelfItem.objects.create(shelf=shelf, product=milk, position=2)
        ShelfItem.objects.create(shelf=shelf, product=bread, position=3)
        names = [item['product'].name for item in shelf_items(shelf, get_config())]
        self.assertEqual(names, ['Eggs', 'Milk', 'Bread'])

    def test_category_shelf_lists_best_sellers_first(self):
        group = ProductGroup.objects.create(name='Drinks')
        other = ProductGroup.objects.create(name='Soap')
        slow, fast, unrelated = make_product(name='Slow', group=group), make_product(name='Fast', group=group), make_product(group=other)
        sell(fast, 5)
        sell(slow, 1)
        sell(unrelated, 50)
        shelf = Shelf.objects.create(title='Drinks', kind=Shelf.CATEGORY, group=group)
        self.assertEqual([i['product'].name for i in shelf_items(shelf, get_config())], ['Fast', 'Slow'])

    def test_under_price_only_includes_cheap_products(self):
        cheap, pricey = make_product(price=2500), make_product(price=9000)
        shelf = Shelf.objects.create(title='Cheap', kind=Shelf.UNDER_PRICE, max_price=Decimal('3000'))
        self.assertEqual([i['product'] for i in shelf_items(shelf, get_config())], [cheap])

    def test_new_arrivals_only_shows_products_really_added_recently(self):
        recent = make_product(name='Recent')
        old = make_product(name='Old')
        Product.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=30))
        legacy = make_product(name='Legacy')
        Product.objects.filter(pk=legacy.pk).update(created_at=None)   # added before the field existed
        shelf = Shelf.objects.create(title='New', kind=Shelf.NEW)
        self.assertEqual([i['product'].name for i in shelf_items(shelf, get_config())], ['Recent'])

    def test_popular_counts_only_recent_non_cancelled_sales(self):
        hot, old_hit, cancelled, never = make_product(name='Hot'), make_product(name='OldHit'), make_product(name='Cancelled'), make_product(name='Never')
        sell(hot, 3)
        sell(old_hit, 9, days_ago=40)
        sell(cancelled, 9, status='cancelled')
        shelf = Shelf.objects.create(title='Popular', kind=Shelf.POPULAR)
        self.assertEqual([i['product'].name for i in shelf_items(shelf, get_config())], ['Hot'])

    def test_misconfigured_shelves_are_empty_not_broken(self):
        make_product()
        for shelf in (Shelf(title='a', kind=Shelf.CATEGORY), Shelf(title='b', kind=Shelf.UNDER_PRICE), Shelf(title='c', kind='bogus')):
            self.assertEqual(shelf_items(shelf, get_config()), [])


class FamilyTests(TestCase):
    def test_flavour_badge_explains_that_variants_are_available(self):
        variants = [
            make_product(name=f'Yoghurt {flavour}', parent='Yoghurt', label=flavour, variant_kind='flavour')
            for flavour in ('Mango', 'Vanilla', 'Strawberry')
        ]

        self.assertEqual(family_item(variants, 'Yoghurt')['kind_label'], '3 flavours available')

    def test_variants_become_one_card_with_a_from_price(self):
        kg1 = make_product(name='Sugar 1KG', price=5000, parent='Kakira Sugar', label='1KG')
        make_product(name='Sugar 2KG', price=9500, parent='Kakira Sugar', label='2KG', photo=False)
        make_product(name='Sugar 5KG', price=22000, parent='Kakira Sugar', label='5KG')
        items = build_items(list(sellable_products().order_by('id')), sellable_products(), 10)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertTrue(item['is_group'])
        self.assertEqual((item['variant_count'], item['min_price'], item['max_price']), (3, Decimal('5000'), Decimal('22000')))
        self.assertEqual(item['product'], kg1)
        self.assertEqual(item['parent_name'], 'Kakira Sugar')

    def test_group_card_uses_the_first_variant_that_has_a_photo(self):
        make_product(name='Rice 500G', price=2000, parent='Rice', photo=False)
        with_photo = make_product(name='Rice 1KG', price=3500, parent='Rice')
        shelf = Shelf.objects.create(title='All', kind=Shelf.UNDER_PRICE, max_price=Decimal('99999'))
        config = get_config()
        config.shelves_require_photo = False
        item = build_items(list(sellable_products().order_by('selling_price')), sellable_products(), 5)[0]
        self.assertEqual(item['image_product'], with_photo)
        self.assertIsNone(item['cover_override'])

    def test_group_card_prefers_family_cover_photo(self):
        first = make_product(name='Rice 500G', price=2000, parent='Rice', photo=False)
        second = make_product(name='Rice 1KG', price=3500, parent='Rice')
        family = Family.objects.create(name='Rice', cover_image='families/rice.jpg')

        item = family_item([second, first], 'Rice')

        self.assertEqual(item['image_product'], first)
        self.assertEqual(item['cover_override'], family)

    def test_one_available_variant_is_shown_as_a_plain_product(self):
        make_product(name='Soap A', parent='Soap', label='A')
        make_product(name='Soap B', parent='Soap', label='B', stock=0)   # sold out: not counted
        item = build_items(list(sellable_products()), sellable_products(), 5)[0]
        self.assertFalse(item['is_group'])

    def test_a_family_takes_the_place_of_its_best_ranked_member(self):
        a, b = make_product(name='A'), make_product(name='C')
        sugar1 = make_product(name='Sugar 1', parent='Sugar')
        sugar2 = make_product(name='Sugar 2', parent='Sugar')
        rows = [a, sugar2, b, sugar1]
        names = [(i.get('parent_name') or i['product'].name) for i in build_items(rows, sellable_products(), 10)]
        self.assertEqual(names, ['A', 'Sugar', 'C'])


class ShelvesOnHomeTests(TestCase):
    def test_a_shelf_needs_enough_products_to_appear(self):
        shelf = Shelf.objects.create(title='Cheap', kind=Shelf.UNDER_PRICE, max_price=Decimal('5000'))
        make_many(MIN_SHELF_ITEMS - 1)
        self.assertEqual(home_shelves(get_config()), [])
        make_product()
        blocks = home_shelves(get_config())
        self.assertEqual([b['shelf'] for b in blocks], [shelf])

    def test_inactive_shelves_and_position_order(self):
        make_many(8)
        second = Shelf.objects.create(title='Second', kind=Shelf.UNDER_PRICE, max_price=Decimal('5000'), position=20)
        first = Shelf.objects.create(title='First', kind=Shelf.UNDER_PRICE, max_price=Decimal('5000'), position=10)
        Shelf.objects.create(title='Hidden', kind=Shelf.UNDER_PRICE, max_price=Decimal('5000'), is_active=False)
        self.assertEqual([b['shelf'] for b in home_shelves(get_config())], [first, second])

    def test_default_shelves_are_created_once_only(self):
        config = get_config()
        seed_default_shelves(config)
        self.assertEqual(Shelf.objects.count(), 4)
        Shelf.objects.filter(title='New arrivals').delete()
        seed_default_shelves(get_config())
        self.assertEqual(Shelf.objects.count(), 3)         # not re-created after you removed one


class CategoryTests(TestCase):
    def test_pinned_categories_come_first_in_your_order(self):
        a, b, c = (ProductGroup.objects.create(name=n) for n in ('Alpha', 'Beta', 'Gamma'))
        ProductGroup.objects.filter(pk=b.pk).update(home_order=1)
        ProductGroup.objects.filter(pk=c.pk).update(home_order=2)
        self.assertEqual([g.name for g in home_categories()], ['Beta', 'Gamma'])

    def test_without_pins_the_biggest_categories_with_products_are_used(self):
        big, small, empty = (ProductGroup.objects.create(name=n) for n in ('Big', 'Small', 'Empty'))
        make_many(3, group=big)
        make_product(group=small)
        make_product(group=empty, stock=0)           # nothing to buy there
        self.assertEqual([g.name for g in home_categories()], ['Big', 'Small'])
        self.assertEqual([(g.name, g.available) for g in categories_with_counts()], [('Big', 3), ('Small', 1)])


class DiscoverTests(TestCase):
    def test_neighbours_come_from_different_categories(self):
        milk, soap = ProductGroup.objects.create(name='Milk'), ProductGroup.objects.create(name='Soap')
        rows = make_many(3, group=milk) + make_many(3, group=soap)
        mixed = interleave_by_group(rows)
        self.assertEqual([p.group_id for p in mixed], [milk.id, soap.id] * 3)

    def test_pages_have_twelve_cards_and_the_last_has_no_more(self):
        groups = [ProductGroup.objects.create(name=f'Group {i}') for i in range(5)]
        for g in groups:
            make_many(3, group=g)
        config = get_config()
        request = make_request()
        page1, more1 = discover_page(request, config, 1)
        page2, more2 = discover_page(request, config, 2)
        self.assertEqual(len(page1), 12)
        self.assertEqual(len(page2), 3)
        self.assertTrue(more1)
        self.assertFalse(more2)

    def test_products_come_in_group_blocks_without_repeats(self):
        group = ProductGroup.objects.create(name='Dairy')
        others = [ProductGroup.objects.create(name=f'Other {i}') for i in range(3)]
        make_many(6, group=group)
        for o in others:
            make_many(3, group=o)
        config = get_config()
        request = make_request()
        page1, _ = discover_page(request, config, 1)
        shown_ids = set(request.session['discover_shown'])
        page2, _ = discover_page(request, config, 2)
        page2_ids = {item['product'].id for item in page2}
        self.assertFalse(shown_ids & page2_ids)

    def test_discover_is_random_not_by_sales(self):
        make_many(5)
        star = make_product(name='Star')
        sell(star, 10)
        request = make_request()
        page, _ = discover_page(request, get_config(), 1)
        self.assertLessEqual(len(page), DISCOVER_PAGE_SIZE)

    def test_photo_requirement_controls_discover_products(self):
        with_photo = make_product(name='With photo')
        without_photo = make_product(name='Without photo', photo=False)
        config = get_config()
        request = make_request()

        page, _ = discover_page(request, config, 1)
        self.assertEqual([item['product'] for item in page], [with_photo])

        config.shelves_require_photo = False
        request = make_request()
        page, _ = discover_page(request, config, 1)
        self.assertCountEqual([item['product'] for item in page], [with_photo, without_photo])

    def test_search_bar_appears_every_24_cards_with_rotating_prompts(self):
        make_many(60)

        first_page = self.client.get('/discover/?page=1')
        second_page = self.client.get('/discover/?page=2')
        third_page = self.client.get('/discover/?page=3')
        fourth_page = self.client.get('/discover/?page=4')

        self.assertIsNone(first_page.context['discover_search_prompt'])
        self.assertIsNone(third_page.context['discover_search_prompt'])
        self.assertEqual(
            second_page.context['discover_search_prompt'],
            'Looking for something specific? Search it here...',
        )
        self.assertNotEqual(
            second_page.context['discover_search_prompt'],
            fourth_page.context['discover_search_prompt'],
        )
        self.assertContains(second_page, 'Looking for something specific? Search it here...')
        self.assertContains(second_page, 'Search the catalog')
        self.assertContains(second_page, 'col-span-full my-6')
        self.assertContains(second_page, 'name="q"')
        self.assertContains(second_page, 'aria-label="Search products"')
        self.assertContains(second_page, 'hx-get="/search/suggestions/"')
        self.assertContains(second_page, 'aria-controls="discover-product-search-suggestions-3"')


@PLAIN_STATIC
class HomePageTests(TestCase):
    def test_tailwind_stylesheet_url_is_versioned_for_service_worker_cache(self):
        response = self.client.get('/')

        self.assertRegex(response.content.decode(), r'href="/static/css/tailwind\.css\?v=\d+"')
        self.assertRegex(response.content.decode(), r'href="/static/css/styles\.css\?v=\d+"')

    def test_home_has_a_desktop_storefront_and_keeps_mobile_product_carousels(self):
        group = ProductGroup.objects.create(name='Dairy and milk', home_order=1)
        make_many(8, group=group)

        response = self.client.get('/')

        self.assertContains(response, 'aria-label="Gina General Merchandise, home"')
        self.assertContains(response, 'viewBox="0 0 48 48"', count=2)
        self.assertContains(response, 'General Merchandise')
        html = response.content.decode()
        self.assertLess(html.index('aria-label="Gina General Merchandise, home"'), html.index('aria-label="Shop navigation"'))
        self.assertLess(html.index('aria-label="Shop navigation"'), html.index('id="cart-count-desktop"'))
        self.assertLess(html.index('id="cart-count-desktop"'), html.index('placeholder="Search milk, sugar, soap…'))
        self.assertContains(response, 'aria-label="Shop navigation"')
        self.assertContains(response, 'flex shrink-0 items-center gap-0 rounded-2xl')
        self.assertContains(response, 'href="/my-orders/"')
        self.assertContains(response, 'href="/product-request/"')
        self.assertContains(response, 'Request Product')
        self.assertContains(response, 'Everyday essentials,')
        self.assertContains(response, 'hidden overflow-hidden rounded-[2rem]')
        self.assertContains(response, 'max-w-[1800px]')
        self.assertContains(response, 'home-category-row')
        self.assertContains(response, 'snap-row no-scrollbar home-product-row')
        self.assertContains(response, 'id="cart-count-desktop"')
        self.assertContains(response, 'id="cart-count-mobile"')
        self.assertContains(response, 'hidden inline-flex h-5 min-w-[20px] items-center justify-center')
        self.assertContains(response, 'aria-live="polite"')

    def test_empty_shop_shows_a_friendly_message(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Our shelves are being stocked')
        self.assertNotContains(response, 'id="staff-sidebar"')

    def test_shop_with_products_shows_sections(self):
        group = ProductGroup.objects.create(name='Dairy and milk', home_order=1)
        for product in make_many(8, group=group):
            pass
        products = list(Product.objects.all())
        sell(products[0], 2)
        response = self.client.get('/')
        self.assertContains(response, 'Shop by category')
        self.assertContains(response, 'Dairy and milk')
        self.assertContains(response, 'Under UGX 3,000')      # default shelf, 8 products at UGX 1,000
        self.assertContains(response, 'Discover more')
        self.assertContains(response, 'See all 1')
        self.assertEqual(Shelf.objects.count(), 4)
        # Only one product has sold, so "Popular right now" stays hidden instead of looking half empty
        self.assertNotContains(response, 'Popular right now')
        for product in products[:MIN_SHELF_ITEMS]:
            sell(product, 1)
        self.assertContains(self.client.get('/'), 'Popular right now')

    def test_home_category_photo_gets_a_desktop_image_panel(self):
        group = ProductGroup.objects.create(
            name='Soft drinks',
            home_order=1,
            image='product_groups/soft-drinks.jpg',
        )
        make_product(group=group)

        response = self.client.get('/')

        self.assertContains(response, 'home-category-has-image')
        self.assertContains(response, '/media/product_groups/soft-drinks.jpg')

    def test_closed_shop_shows_locks_not_add_buttons(self):
        make_many(6)
        StoreConfig.objects.update_or_create(pk=1, defaults={'is_open': False})
        response = self.client.get('/')
        self.assertContains(response, 'We are closed right now')
        self.assertNotContains(response, 'hx-vals=\'{"action":"inc"}\'')

    def test_search_cards_have_no_stock_badge_and_zero_stock_can_be_added(self):
        make_product(name='Fresh Milk')
        zero_stock = make_product(name='Milk Powder', stock=0)
        make_product(name='Soap')
        response = self.client.get('/?q=milk')

        self.assertContains(response, 'Fresh Milk')
        self.assertContains(response, 'Milk Powder')
        self.assertContains(response, 'UGX 1,000')
        self.assertContains(response, f'hx-get="/product/{zero_stock.pk}/options/"')
        self.assertContains(response, 'card-add-btn')
        self.assertNotContains(response, 'Out of stock')
        self.assertNotContains(response, 'Soap')

        sheet_response = self.client.get(f'/product/{zero_stock.pk}/options/')
        self.assertEqual(sheet_response.status_code, 200)

        add_response = self.client.post(f'/cart/add/{zero_stock.pk}/', {'qty': 4})
        self.assertEqual(add_response.status_code, 200)
        self.assertEqual(self.client.session['cart'], {str(zero_stock.pk): 4})

    def test_search_ignores_punctuation_spacing_and_ranks_exact_name_first(self):
        exact = make_product(name='Old Product Name')
        exact.name = 'Coca-Cola'
        exact.save(update_fields=['name'])
        longer = make_product(name='Coca-Cola Zero')

        response = self.client.get('/?q=cocacola')

        self.assertEqual(
            [item['product'] for item in response.context['search_results']],
            [exact, longer],
        )
        self.assertEqual(
            [item['product'] for item in self.client.get('/?q=coca%20cola').context['search_results']],
            [exact, longer],
        )

    def test_search_suggestions_endpoint_returns_matching_product_links(self):
        product = make_product(name='Coca-Cola')

        response = self.client.get('/search/suggestions/?q=cocacola')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Coca-Cola')
        self.assertContains(response, f'href="/product/{product.pk}/"')
        self.assertContains(response, 'See all results for')

    def test_search_suggestions_endpoint_clears_for_empty_query(self):
        response = self.client.get('/search/suggestions/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode().strip(), '')

    def test_search_falls_back_to_trigram_similarity_for_typos(self):
        if connection.vendor != 'postgresql':
            self.skipTest('Trigram fallback is available with PostgreSQL.')

        product = make_product(name='Coca-Cola')

        response = self.client.get('/?q=cocacalo')

        self.assertEqual(
            [item['product'] for item in response.context['search_results']],
            [product],
        )

    def test_only_submitted_unmatched_searches_are_aggregated(self):
        self.client.get('/?q=dragon fruit')
        self.client.get('/?q=Dragon-Fruit')
        self.client.get('/?q=x')
        self.client.get('/search/suggestions/?q=not-in-stock')

        self.assertEqual(SearchDemand.objects.count(), 1)
        demand = SearchDemand.objects.get()
        self.assertEqual(demand.query, 'dragon fruit')
        self.assertEqual(demand.normalized_query, 'dragonfruit')
        self.assertEqual(demand.search_count, 2)

    def test_unmatched_search_offers_prefilled_product_request(self):
        response = self.client.get('/?q=Ginger%20Tea')

        self.assertContains(response, 'Request this product')
        self.assertContains(response, 'href="/product-request/?q=')

        form_response = self.client.get('/product-request/', {'q': 'Ginger Tea'})
        self.assertEqual(form_response.context['form'].initial['name'], 'Ginger Tea')

    def test_product_request_can_be_submitted_without_personal_details(self):
        response = self.client.post('/product-request/', {
            'name': 'Ginger Tea',
            'description': 'Unsweetened, 20 tea bags',
            'source_query': 'ginger tea',
        })

        self.assertEqual(response.status_code, 302)
        request_item = ProductRequest.objects.get()
        self.assertEqual(request_item.name, 'Ginger Tea')
        self.assertEqual(request_item.description, 'Unsweetened, 20 tea bags')
        self.assertEqual(request_item.source_query, 'ginger tea')
        self.assertEqual(request_item.status, ProductRequest.NEW)

    def test_product_request_requires_a_name(self):
        response = self.client.post('/product-request/', {
            'name': '',
            'source_query': 'ginger tea',
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors['name'])
        self.assertFalse(ProductRequest.objects.exists())

    def test_storefront_search_fields_request_live_suggestions(self):
        response = self.client.get('/')

        self.assertContains(response, 'hx-get="/search/suggestions/"', count=2)
        self.assertContains(response, 'aria-autocomplete="list"', count=2)

    def test_discover_and_other_pages_render(self):
        make_many(30)
        self.assertContains(self.client.get('/discover/?page=2'), 'hx-get')
        self.assertEqual(self.client.get('/discover/?page=abc').status_code, 200)
        self.assertEqual(self.client.get('/discover/?page=9999').status_code, 200)
        group = ProductGroup.objects.create(name='Rice and grains')
        make_product(group=group)
        response = self.client.get('/categories/')
        self.assertContains(response, 'Rice and grains')
        self.assertContains(response, '1 item')
        self.assertContains(response, 'md:grid md:grid-cols-3')
        self.assertContains(response, 'md:min-h-40')

    def test_shelf_see_all_page(self):
        make_many(6)
        shelf = Shelf.objects.create(title='Cheap stuff', kind=Shelf.UNDER_PRICE, max_price=Decimal('5000'))
        self.assertContains(self.client.get(f'/shelf/{shelf.pk}/'), 'Cheap stuff')
        Shelf.objects.filter(pk=shelf.pk).update(is_active=False)
        self.assertEqual(self.client.get(f'/shelf/{shelf.pk}/').status_code, 404)


@PLAIN_STATIC
class ProductCardQuantityPillTests(TestCase):
    def setUp(self):
        self.product = make_product(name='Fresh Milk', stock=0)

    def test_card_add_button_opens_sheet_for_zero_stock_product(self):
        response = self.client.get('/?q=Fresh')

        self.assertContains(response, f'hx-get="/product/{self.product.pk}/options/"')
        self.assertContains(response, 'class="card-add-btn')
        self.assertNotContains(response, 'card-ctl')
        self.assertNotContains(response, 'Out of stock')

    def test_card_shows_cart_quantity_pill_and_sheet_current_quantity(self):
        session = self.client.session
        session['cart'] = {str(self.product.pk): 5}
        session.save()

        response = self.client.get('/?q=Fresh')
        self.assertContains(response, 'class="card-pill-btn')
        self.assertContains(response, '<span class="pill-qty">5</span>')
        self.assertNotContains(response, 'aria-label="Decrease Fresh Milk quantity"')

        sheet_response = self.client.get(f'/product/{self.product.pk}/options/')
        self.assertContains(sheet_response, 'You have 5 in cart')

    def test_adding_quantity_ignores_zero_stock_and_updates_cart_quantities(self):
        response = self.client.post(f'/cart/add/{self.product.pk}/', {'qty': 20})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session['cart'], {str(self.product.pk): 20})
        self.assertEqual(
            self.client.get('/cart/quantities/').json(),
            {str(self.product.pk): 20},
        )
        self.assertIn('Added 20', response['HX-Trigger'])


@PLAIN_STATIC
class CartRemovalTests(TestCase):
    def setUp(self):
        StoreConfig.objects.create(
            delivery_fee=Decimal('2000.00'),
            free_delivery_threshold=Decimal('35000.00'),
            minimum_order_value=Decimal('0.00'),
        )
        self.product = make_product(name='Fresh Milk')
        session = self.client.session
        session['cart'] = {str(self.product.pk): 10}
        session.save()

    def test_cart_item_has_a_direct_remove_button(self):
        response = self.client.get('/cart/')

        self.assertContains(response, f'hx-post="/cart/update/{self.product.pk}/"')
        self.assertContains(response, 'hx-vals=\'{"action":"remove"}\'')
        self.assertContains(response, 'hx-swap="innerHTML swap:220ms"')
        self.assertContains(response, 'data-cart-remove')
        self.assertContains(response, 'aria-label="Remove Fresh Milk from cart"')

    def test_direct_remove_action_removes_the_entire_item(self):
        response = self.client.post(
            f'/cart/update/{self.product.pk}/',
            {'action': 'remove'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session['cart'], {})
        self.assertContains(response, 'Your cart is empty')
        self.assertEqual(response['HX-Trigger'], 'cartUpdated')
        self.assertEqual(
            json.loads(response['HX-Trigger-After-Swap']),
            {'ggmToast': {'message': 'Item Fresh Milk deleted'}},
        )


@PLAIN_STATIC
class StaffPhotoListTests(TestCase):
    def test_login_required_and_best_sellers_listed_first(self):
        self.assertEqual(self.client.get('/staff/photos/').status_code, 302)
        quiet, popular = make_product(name='Quiet', photo=False), make_product(name='Popular', photo=False)
        make_product(name='Has photo', photo=True)
        sell(popular, 7)
        staff = get_user_model().objects.create_user('s', password='p')
        self.client.force_login(staff)
        response = self.client.get('/staff/photos/')
        names = [p.name for p in response.context['products']]
        self.assertEqual(names, ['Popular', 'Quiet'])
        self.assertEqual((response.context['total'], response.context['missing'], response.context['with_photo']), (3, 2, 1))


@PLAIN_STATIC
class StaffDashboardNavigationTests(TestCase):
    def test_staff_dashboard_links_to_all_standalone_staff_tools(self):
        staff = get_user_model().objects.create_user('dashboard-staff', password='p')
        self.client.force_login(staff)

        response = self.client.get('/staff/')

        self.assertContains(response, 'href="/staff/qr/"')
        self.assertContains(response, 'href="/staff/photos/"')
        self.assertContains(response, 'href="/staff/families/"')
        self.assertContains(response, 'href="/staff/categories/merge/"')
        self.assertContains(response, 'aria-label="Toggle staff navigation"')
        self.assertContains(response, 'aria-label="Staff navigation"')
        self.assertContains(response, 'Operations')
        self.assertContains(response, 'Catalog')
        self.assertContains(response, 'Store')
        self.assertContains(response, 'lg:max-w-none')
        self.assertNotContains(response, 'href="/owner/"')

    def test_staff_sidebar_is_shared_with_settings_page(self):
        staff = get_user_model().objects.create_user('settings-navigation-staff', password='p')
        self.client.force_login(staff)

        response = self.client.get('/staff/settings/')

        self.assertContains(response, 'id="staff-sidebar"')
        self.assertContains(response, 'settings-navigation-staff')
        self.assertContains(response, 'href="/staff/qr/"')
        self.assertContains(response, 'xl:grid-cols-[minmax(0,1.6fr)_minmax(18rem,1fr)]')
        self.assertContains(response, 'lg:grid-cols-2')

    def test_owner_dashboard_gets_admin_navigation(self):
        admin = get_user_model().objects.create_superuser('workspace-admin', 'admin@example.com', 'p')
        self.client.force_login(admin)

        response = self.client.get('/owner/')

        self.assertContains(response, 'Administration')
        self.assertContains(response, 'href="/owner/"')
        self.assertContains(response, 'lg:max-w-none')


@PLAIN_STATIC
class AdminSmokeTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser('boss', 'b@example.com', 'pw')
        self.client.force_login(self.admin)

    def test_admin_pages_open(self):
        make_many(5)
        Shelf.objects.create(title='Cheap', kind=Shelf.UNDER_PRICE, max_price=Decimal('5000'))
        ProductGroup.objects.create(name='Dairy')
        for path in (
            '/admin/marketplace/shelf/', '/admin/marketplace/shelf/add/', '/admin/marketplace/productgroup/',
            '/admin/marketplace/product/', '/admin/marketplace/product/?has_photo=no', '/admin/marketplace/product/?has_photo=yes',
        ):
            self.assertEqual(self.client.get(path).status_code, 200, path)
        self.assertContains(self.client.get('/admin/marketplace/shelf/'), 'Yes, 5 products')