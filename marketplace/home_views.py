"""Home page and the pages around it: shelves, discover grid and all categories."""

from django.contrib.auth.decorators import login_required
from django.contrib.postgres.search import TrigramSimilarity
from django.db import connection
from django.db.models import Case, Count, F, IntegerField, Q, Value, When
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET

from .models import Customer, FeaturedCampaign, Product, ProductGroup, SearchDemand, Shelf
from .product_search import normalize_search_text
from .shelves import (
    DISCOVER_PAGE_SIZE, OVERFETCH, _units_sold, build_items, categories_with_counts, discover_page, family_kind,
    get_config, home_categories, home_shelves, kind_word, loose_products, sellable_products, seed_default_shelves,
    shelf_queryset,
)

SEARCH_LIMIT = 50
SEARCH_SUGGESTION_LIMIT = 8
SHELF_PAGE_LIMIT = 120
MAX_DISCOVER_PAGE = 20
POPULAR_SEARCHES = ['milk', 'sugar', 'rice', 'eggs', 'bread', 'soap', 'cooking oil']
DISCOVER_SEARCH_INTERVAL = 24
DISCOVER_SEARCH_PROMPTS = (
    'Looking for something specific? Search it here...',
    'Need a household essential? Find it here...',
    'Hunting for a favourite? Search our products...',
    'Know what you need? Type it in...',
    'Your next shopping find is just a search away...',
    'Searching for a particular brand or item?',
    "Can't spot what you need? Try searching...",
    'Find your everyday essentials right here...',
    'Looking for a specific product? Start typing...',
    'Got something in mind? Search the store...',
    'Find the perfect item for your home...',
    'Search for your favourite pantry staples...',
    'Need it today? Look it up here...',
    'Discover more of what you love - search here...',
    'Type a product name to find it faster...',
    'Shopping for something special? Search here...',
    "Let's find exactly what you're looking for...",
    'Your shopping list starts with a quick search...',
    'Find more essentials for your home...',
    'Searching for an item? We can help...',
)


def _record_unmatched_search(query):
    normalized_query = normalize_search_text(query)[:255]
    if len(normalized_query) < 2:
        return

    now = timezone.now()
    demand, created = SearchDemand.objects.get_or_create(
        normalized_query=normalized_query,
        defaults={
            'query': query[:255],
            'first_searched_at': now,
            'last_searched_at': now,
        },
    )
    if not created:
        SearchDemand.objects.filter(pk=demand.pk).update(
            search_count=F('search_count') + 1,
            last_searched_at=now,
        )


def _search_products(query, limit):
    normalized_query = normalize_search_text(query)
    matches = (
        Q(name__icontains=query)
        | Q(code__icontains=query)
        | Q(parent_group__icontains=query)
        | Q(variant_label__icontains=query)
        | Q(group__name__icontains=query)
    )
    rank_conditions = [When(code__iexact=query, then=Value(0))]
    if normalized_query:
        matches |= Q(search_key__contains=normalized_query)
        rank_conditions.extend((
            When(search_key=normalized_query, then=Value(0)),
            When(search_key__startswith=normalized_query, then=Value(1)),
        ))

    products = (
        loose_products()
        .filter(matches)
        .annotate(
            search_rank=Case(
                *rank_conditions,
                default=Value(2),
                output_field=IntegerField(),
            )
        )
        .order_by('search_rank', 'name')
    )
    rows = list(products[:limit])

    if not rows and connection.vendor == 'postgresql' and len(normalized_query) >= 4:
        rows = list(
            loose_products()
            .annotate(similarity=TrigramSimilarity('search_key', normalized_query))
            .filter(similarity__gte=0.3)
            .order_by('-similarity', 'name')[:limit]
        )
    return rows


@ensure_csrf_cookie
def home(request):
    config = get_config()
    query = request.GET.get('q', '').strip()

    if query:
        rows = _search_products(query, SEARCH_LIMIT)
        if not rows:
            _record_unmatched_search(query)
        return render(request, 'marketplace/home.html', {
            'config': config,
            'query': query,
            'search_results': build_items(rows, loose_products(), SEARCH_LIMIT),
        })

    seed_default_shelves(config)

    now = timezone.now()
    active_campaigns = FeaturedCampaign.objects.filter(is_active=True, starts_at__lte=now, ends_at__gte=now)
    featured_products = list(
        Product.objects.filter(featured_in__in=active_campaigns, is_active=True, selling_price__gt=0)
        .select_related('unit').distinct()[:12]
    )

    current_customer = None
    customer_id = request.session.get('customer_id')
    if customer_id:
        try:
            current_customer = Customer.objects.get(id=customer_id)
        except (Customer.DoesNotExist, ValueError, TypeError):
            request.session.pop('customer_id', None)

    frequent_products = []
    if current_customer:
        frequent_products = list(
            Product.objects.filter(orderitem__order__customer=current_customer, is_active=True, selling_price__gt=0)
            .select_related('unit').annotate(times_ordered=Count('orderitem')).order_by('-times_ordered')[:8]
        )

    discover_items, has_more = discover_page(request, config, 1)
    category_count = len(categories_with_counts())

    return render(request, 'marketplace/home.html', {
        'config': config,
        'query': '',
        'current_customer': current_customer,
        'popular_searches': POPULAR_SEARCHES,
        'pinned_groups': home_categories(),
        'category_count': category_count,
        'frequent_products': frequent_products,
        'featured_products': featured_products,
        'shelves': home_shelves(config),
        'discover_items': discover_items,
        'discover_has_more': has_more,
        'discover_next_page': 2,
    })


@require_GET
def search_suggestions(request):
    query = request.GET.get('q', '').strip()
    rows = _search_products(query, SEARCH_SUGGESTION_LIMIT) if query else []
    suggestions = build_items(rows, loose_products(), SEARCH_SUGGESTION_LIMIT) if rows else []
    return render(request, 'marketplace/_search_suggestions.html', {
        'query': query,
        'suggestions': suggestions,
    })


def discover(request):
    """HTMX: the next page of the 'Discover more' grid."""
    try:
        page = int(request.GET.get('page', '1'))
    except ValueError:
        page = 1
    page = max(1, min(page, MAX_DISCOVER_PAGE))
    items, has_more = discover_page(request, get_config(), page)
    search_prompt = None
    if page * DISCOVER_PAGE_SIZE % DISCOVER_SEARCH_INTERVAL == 0:
        prompt_index = (page * DISCOVER_PAGE_SIZE // DISCOVER_SEARCH_INTERVAL - 1) % len(DISCOVER_SEARCH_PROMPTS)
        search_prompt = DISCOVER_SEARCH_PROMPTS[prompt_index]
    return render(request, 'marketplace/_discover_page.html', {
        'discover_items': items,
        'discover_has_more': has_more,
        'discover_next_page': page + 1,
        'discover_search_prompt': search_prompt,
    })


def all_categories(request):
    return render(request, 'marketplace/all_categories.html', {'groups': categories_with_counts()})


def shelf_detail(request, shelf_id):
    """The 'See all' page of a shelf."""
    shelf = get_object_or_404(Shelf, pk=shelf_id, is_active=True)
    config = get_config()
    rows = list(shelf_queryset(shelf, config)[: SHELF_PAGE_LIMIT * OVERFETCH])
    return render(request, 'marketplace/shelf_detail.html', {
        'shelf': shelf,
        'items': build_items(rows, sellable_products(), SHELF_PAGE_LIMIT),
    })


# ---------------------------------------------------------------- category page and the options sheet

def product_list(request, group_id):
    """All products of one category; sizes and flavours of the same product share one card."""
    group = get_object_or_404(ProductGroup, id=group_id)
    rows = list(loose_products().filter(group=group).order_by('name'))
    return render(request, 'marketplace/product_list.html', {
        'group': group,
        'products': build_items(rows, loose_products(), len(rows) + 1),
        'config': get_config(),
    })


def product_options(request, product_id):
    """HTMX: the sheet for adding a product with variant selection and a chosen quantity."""
    product = get_object_or_404(Product, id=product_id, is_active=True)
    if product.parent_group:
        variants = list(
            loose_products()
            .filter(parent_group=product.parent_group)
            .order_by('selling_price', 'name')
        )
    else:
        variants = [product]

    cart = request.session.get('cart', {})
    current_qty = int(cart.get(str(product.id), 0))

    return render(request, 'marketplace/_add_sheet.html', {
        'product': product,
        'variants': variants,
        'family_name': product.parent_group or product.name,
        'kind_word': kind_word(family_kind(variants)),
        'current_qty': current_qty,
    })


# ---------------------------------------------------------------- staff: photo to-do list

@login_required
def staff_photo_todo(request):
    """Products still without a photo, the best sellers first, so photographing starts where it matters."""
    active = Product.objects.filter(is_active=True, selling_price__gt=0)
    without_photo = active.filter(Q(image='') | Q(image__isnull=True))
    products = list(
        without_photo.select_related('group').annotate(sold=_units_sold()).order_by('-sold', 'name')[:100]
    )
    total = active.count()
    missing = without_photo.count()
    return render(request, 'marketplace/staff_photo_todo.html', {
        'products': products,
        'total': total,
        'missing': missing,
        'with_photo': total - missing,
        'config': get_config(),
    })