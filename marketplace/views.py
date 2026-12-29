"""
Views for the GGM Store marketplace app.
"""

import json
import logging
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from zipfile import BadZipFile

import openpyxl
from openpyxl.utils.exceptions import InvalidFileException

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import render, get_object_or_404, redirect
from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse
from django.contrib import messages
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib.admin.views.decorators import staff_member_required
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.core.paginator import Paginator
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import ensure_csrf_cookie
from pywebpush import WebPushException, webpush
from .models import (
    Apartment,
    Customer,
    FeaturedCampaign,
    Order,
    OrderItem,
    Product,
    ProductBulkOption,
    ProductRequest,
    ProductGroup,
    PushSubscription,
    SearchDemand,
    StoreConfig,
    WhatsAppNotificationLog,
)
from .forms import ProductRequestForm
from .dashboard_stats import RANGE_CHOICES, clean_range, delivery_time_stats, outreach_stats, window
from .shelves import family_kind, kind_label

logger = logging.getLogger(__name__)


# ---------- Cart helpers ----------

def _get_cart(request):
    """Return session cart. Format: { 'product_id_str': quantity_int }"""
    return request.session.get('cart', {})


def _save_cart(request, cart):
    request.session['cart'] = cart
    request.session.modified = True


def _cart_total_items(cart):
    return sum(int(q) for q in cart.values())


def _group_products(queryset):
    grouped = {}
    display_items = []

    for product in queryset:
        if product.parent_group:
            grouped.setdefault(product.parent_group, []).append(product)
            continue

        display_items.append({
            'product': product,
            'image_product': product,
            'is_group': False,
            'min_price': product.selling_price,
            'max_price': product.selling_price,
            'variant_count': 0,
        })

    for parent_name, variants in grouped.items():
        variants.sort(key=lambda variant: (variant.selling_price, variant.name))
        representative = variants[0]
        image_product = next((v for v in variants if v.image), representative)

        display_items.append({
            'product': representative,
            'image_product': image_product,
            'is_group': True,
            'min_price': variants[0].selling_price,
            'max_price': variants[-1].selling_price,
            'variant_count': len(variants),
            'kind_label': kind_label(family_kind(variants), len(variants)),
            'parent_name': parent_name,
        })

    display_items.sort(
        key=lambda item: (item.get('parent_name') or item['product'].name).casefold()
    )
    return display_items


# ---------- Views ----------
@ensure_csrf_cookie
def home(request):
    query = request.GET.get('q', '').strip()
    groups = ProductGroup.objects.all().order_by('name')
    search_results = []
    now = timezone.now()
    active_campaigns = FeaturedCampaign.objects.filter(
        is_active=True,
        starts_at__lte=now,
        ends_at__gte=now,
    )
    featured_products = Product.objects.filter(
        featured_in__in=active_campaigns,
        is_active=True,
        selling_price__gt=0,
    ).select_related('unit').distinct()[:12]
    current_customer = None

    customer_id = request.session.get('customer_id')
    if customer_id:
        try:
            current_customer = Customer.objects.get(id=customer_id)
        except (Customer.DoesNotExist, ValueError, TypeError):
            request.session.pop('customer_id', None)

    frequent_products = []
    if current_customer:
        frequent_products = Product.objects.filter(
            orderitem__order__customer=current_customer,
            is_active=True,
            selling_price__gt=0,
        ).select_related('unit').annotate(
            times_ordered=Count('orderitem')
        ).order_by('-times_ordered')[:6]

    if query:
        raw_products = Product.objects.filter(
            Q(name__icontains=query) | Q(code__icontains=query),
            is_active=True,
            selling_price__gt=0,
        ).select_related('unit').order_by('name')[:50]
        search_results = _group_products(raw_products)[:50]

    config = _get_store_config()
    return render(request, 'marketplace/home.html', {
        'groups': groups,
        'query': query,
        'search_results': search_results,
        'current_customer': current_customer,
        'frequent_products': frequent_products,
        'featured_products': featured_products,
        'config': config,
    })


def product_list(request, group_id):
    group = get_object_or_404(ProductGroup, id=group_id)
    raw_products = Product.objects.filter(
        group=group, is_active=True, selling_price__gt=0
    ).select_related('unit').order_by('name')
    products = _group_products(raw_products)
    return render(request, 'marketplace/product_list.html', {
        'group': group,
        'products': products,
        'config': _get_store_config(),
    })


def cart_count(request):
    """Returns just the total quantity in cart (as plain text)."""
    cart = _get_cart(request)
    return HttpResponse(str(_cart_total_items(cart)))

def cart_bar(request):
    """Floating cart summary (HTMX partial). Empty body when the cart is empty."""
    if not _get_cart(request):
        return HttpResponse('')
    context = _cart_context(request)
    if not context['items']:
        return HttpResponse('')
    return render(request, 'marketplace/_cart_bar.html', {
        'item_count': sum(item['quantity'] for item in context['items']),
        'subtotal': context['subtotal'],
        'amount_for_free_delivery': context['amount_for_free_delivery'],
        'amount_for_minimum': context['amount_for_minimum'],
    })


@require_POST
def add_to_cart(request, product_id):
    """Add N packs of a product (or bulk option) and trigger cart count and toast updates."""
    config = _get_store_config()
    if not config.is_open:
        return HttpResponseForbidden("Store is closed")

    product = get_object_or_404(Product, id=product_id, is_active=True)
    if product.manually_disabled:
        return HttpResponse('Unavailable', status=409)

    bulk_option_id_raw = (request.POST.get('bulk_option_id') or '').strip()
    bulk_option = None
    if bulk_option_id_raw:
        try:
            bulk_option = ProductBulkOption.objects.get(
                id=int(bulk_option_id_raw),
                product=product,
                is_active=True,
            )
        except (ProductBulkOption.DoesNotExist, ValueError, TypeError):
            return HttpResponse('Invalid packaging option', status=400)

    try:
        qty = int(request.POST.get('qty', '1'))
    except (TypeError, ValueError):
        qty = 1
    qty = max(1, qty)

    cart = _get_cart(request)
    key = f'{product.id}:{bulk_option.id}' if bulk_option else str(product.id)
    current_pack_qty = int(cart.get(key, 0))

    stock_error = _ghost_stock_error_for_bulk(product, bulk_option, qty, cart, config)
    if stock_error:
        return HttpResponse(stock_error, status=409)

    cart[key] = current_pack_qty + qty
    _save_cart(request, cart)

    total = _cart_total_items(cart)
    label = product.parent_group or product.name
    if bulk_option:
        label = f'{label} ({bulk_option.label})'
    response = HttpResponse(str(total))
    response['HX-Trigger'] = json.dumps({
        'cartUpdated': '',
        'ggmToast': {'message': f'Added {qty} × {label}'},
    })
    return response


@require_POST
def add_many_to_cart(request):
    """Add multiple (product_id, bulk_option_id, qty) triples in one atomic request."""
    config = _get_store_config()
    if not config.is_open:
        return HttpResponseForbidden("Store is closed")

    raw = request.POST.get('items', '')
    if not raw:
        return HttpResponse('No items', status=400)
    try:
        items = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return HttpResponse('Invalid items payload', status=400)
    return _add_cart_items(request, items, config=config)


def _add_cart_items(request, items, success_message=None, config=None):
    """Validate a batch before merging it into the session cart."""
    config = config or _get_store_config()
    if not config.is_open:
        return HttpResponseForbidden("Store is closed")

    if not isinstance(items, list) or not items:
        return HttpResponse('No items', status=400)

    cart = _get_cart(request)
    pieces_per_product = {}
    resolved = []

    for entry in items:
        if not isinstance(entry, dict):
            return HttpResponse('Invalid item', status=400)
        try:
            product_id = int(entry.get('product_id'))
            qty = int(entry.get('qty', 0))
        except (TypeError, ValueError):
            return HttpResponse('Invalid item', status=400)
        if qty <= 0:
            continue

        product = Product.objects.filter(id=product_id, is_active=True).first()
        if not product:
            return HttpResponse(f'Product {product_id} is unavailable', status=409)
        if product.manually_disabled:
            return HttpResponse(f'{product.parent_group or product.name} is unavailable', status=409)

        bulk_option = None
        bulk_option_id = entry.get('bulk_option_id')
        if bulk_option_id:
            try:
                bulk_option = ProductBulkOption.objects.get(
                    id=int(bulk_option_id),
                    product=product,
                    is_active=True,
                )
            except (ProductBulkOption.DoesNotExist, TypeError, ValueError):
                return HttpResponse('Invalid packaging option', status=400)

        pieces = qty * (bulk_option.pieces_per_pack if bulk_option else 1)
        pieces_per_product[product.id] = pieces_per_product.get(product.id, 0) + pieces
        resolved.append((product, bulk_option, qty))

    if not resolved:
        return HttpResponse('No items', status=400)

    if not config.ghost_stock_enabled:
        for product_id, new_pieces in pieces_per_product.items():
            product = Product.objects.filter(id=product_id).first()
            if not product:
                continue
            existing = _pieces_in_cart_for(product_id, cart)
            name = product.parent_group or product.name
            if product.stock_quantity <= 0:
                return HttpResponse(f'{name} is out of stock', status=409)
            if existing + new_pieces > product.stock_quantity:
                remaining = max(0, int(product.stock_quantity) - existing)
                return HttpResponse(
                    f'Only {remaining} more piece{"s" if remaining != 1 else ""} of {name} in stock',
                    status=409,
                )

    total_added = 0
    for product, bulk_option, qty in resolved:
        key = f'{product.id}:{bulk_option.id}' if bulk_option else str(product.id)
        cart[key] = int(cart.get(key, 0)) + qty
        total_added += qty

    _save_cart(request, cart)

    total = _cart_total_items(cart)
    response = HttpResponse(str(total))
    response['HX-Trigger'] = json.dumps({
        'cartUpdated': '',
        'ggmToast': {
            'message': success_message or (
                f'Added {total_added} item{"s" if total_added != 1 else ""} to cart'
            ),
        },
    })
    return response


def cart_quantities_json(request):
    """Return {product_id: singles_qty} — bulk-option lines are excluded, so the card pill
    reflects only the customer's single-unit count for that product."""
    cart = _get_cart(request)
    result = {}
    for key, qty in cart.items():
        _base_id, _, opt_id = key.partition(':')
        if opt_id:
            continue
        result[_base_id] = int(qty)
    return JsonResponse(result)


# ---------- Cart page + updates ----------

def _get_store_config():
    config, _ = StoreConfig.objects.get_or_create(pk=1)
    return config


def _pieces_in_cart_for(product_id, cart):
    """Total pieces of `product_id` in the cart, counting each bulk pack as pieces_per_pack."""
    total = 0
    for key, qty in cart.items():
        base_id, _, opt_id = key.partition(':')
        if base_id != str(product_id):
            continue
        pieces = 1
        if opt_id:
            try:
                pieces = ProductBulkOption.objects.only('pieces_per_pack').get(
                    id=int(opt_id),
                ).pieces_per_pack
            except (ProductBulkOption.DoesNotExist, ValueError, TypeError):
                continue
        total += int(qty) * pieces
    return total


def _ghost_stock_error_for_bulk(product, bulk_option, requested_qty, cart, config):
    """Ghost-stock check that counts *pieces*, not packs, across the whole cart for this product."""
    if config.ghost_stock_enabled:
        return None
    pieces_available = int(product.stock_quantity)
    if pieces_available <= 0:
        return 'Out of stock'
    requested_pieces = requested_qty * (bulk_option.pieces_per_pack if bulk_option else 1)
    already = _pieces_in_cart_for(product.id, cart)
    if already + requested_pieces > pieces_available:
        remaining = max(0, pieces_available - already)
        if remaining <= 0:
            return 'You already have the maximum in stock'
        return f'Only {remaining} more in stock'
    return None


def _recalculate_order(order):
    """Recalculates subtotal, delivery fee, and total for an order."""
    subtotal = sum(
        (item.quantity * item.price_at_time_of_order) for item in order.items.all()
    )
    config = _get_store_config()
    delivery_fee = _calculate_delivery_fee(subtotal, order.customer.apartment, config)

    order.total_amount = subtotal + delivery_fee
    order.delivery_fee = delivery_fee
    order.is_modified = True
    order.save(update_fields=['total_amount', 'delivery_fee', 'is_modified', 'updated_at'])
    return order


def _send_push_to_customer(customer, title, body, url):
    if not customer:
        return

    subscriptions = customer.push_subscriptions.all()
    if not subscriptions.exists():
        return
    if not settings.VAPID_PRIVATE_KEY or not settings.VAPID_ADMIN_EMAIL:
        logger.error('Push notifications are unavailable: VAPID settings are missing.')
        return

    payload = json.dumps({
        'title': title,
        'body': body,
        'url': url,
    })
    for subscription in subscriptions:
        try:
            webpush(
                subscription_info={
                    'endpoint': subscription.endpoint,
                    'keys': {
                        'p256dh': subscription.p256dh,
                        'auth': subscription.auth,
                    },
                },
                data=payload,
                vapid_private_key=settings.VAPID_PRIVATE_KEY,
                vapid_claims={
                    'sub': f'mailto:{settings.VAPID_ADMIN_EMAIL}',
                },
                ttl=3600,
                timeout=10,
            )
        except WebPushException as exc:
            status_code = (
                exc.response.status_code
                if exc.response is not None
                else None
            )
            if status_code in {404, 410}:
                subscription.delete()
                logger.info(
                    'Removed expired push subscription id=%s (HTTP %s).',
                    subscription.pk,
                    status_code,
                )
            else:
                logger.warning(
                    'Push delivery failed for subscription id=%s (HTTP %s).',
                    subscription.pk,
                    status_code or 'unknown',
                )


def store_open_required(view_func):
    @wraps(view_func)
    def wrapped_view(request, *args, **kwargs):
        config = _get_store_config()
        if not config.is_open:
            messages.error(request, config.closed_message)
            return redirect('cart_view')
        return view_func(request, *args, **kwargs)

    return wrapped_view


def _calculate_delivery_fee(subtotal, apartment=None, config=None):
    config = config or _get_store_config()
    if subtotal >= config.free_delivery_threshold:
        return Decimal('0.00')
    if apartment and apartment.delivery_fee_override is not None:
        return apartment.delivery_fee_override
    return config.delivery_fee


def _cart_details(request, apartment_id=None):
    """Build cart items and calculated order totals for the selected apartment."""
    cart = _get_cart(request)
    items = []
    subtotal = Decimal('0.00')
    for key, qty in cart.items():
        base_id_str, _, opt_id_str = key.partition(':')
        try:
            product = Product.objects.get(id=int(base_id_str), is_active=True)
        except Product.DoesNotExist:
            continue

        bulk_option = None
        if opt_id_str:
            try:
                bulk_option = ProductBulkOption.objects.get(
                    id=int(opt_id_str),
                    product=product,
                    is_active=True,
                )
            except (ProductBulkOption.DoesNotExist, ValueError, TypeError):
                continue
            unit_price = bulk_option.price
            pieces_per_pack = bulk_option.pieces_per_pack
            bulk_label = bulk_option.label
        else:
            unit_price = product.selling_price
            pieces_per_pack = 1
            bulk_label = ''

        line_total = unit_price * int(qty)
        subtotal += line_total
        items.append({
            'product': product,
            'bulk_option': bulk_option,
            'bulk_label': bulk_label,
            'pieces_per_pack': pieces_per_pack,
            'unit_price': unit_price,
            'quantity': int(qty),
            'line_total': line_total,
            'cart_key': key,
        })

    config = _get_store_config()
    apartment = None
    if apartment_id:
        try:
            apartment = Apartment.objects.get(pk=apartment_id, is_served=True)
        except (ValueError, TypeError):
            apartment = None
    delivery_fee = _calculate_delivery_fee(subtotal, apartment, config)
    grand_total = subtotal + delivery_fee
    amount_for_free_delivery = max(
        config.free_delivery_threshold - subtotal,
        Decimal('0.00'),
    ) if subtotal > 0 else Decimal('0.00')
    return (
        items,
        subtotal,
        delivery_fee,
        grand_total,
        amount_for_free_delivery,
        config,
    )


def _saved_apartment_id(request):
    """Apartment to price delivery for: a scanned QR code wins, then the saved customer's apartment."""
    scanned_id = request.session.get('qr_apartment_id')
    if scanned_id and Apartment.objects.filter(pk=scanned_id, is_served=True).exists():
        return scanned_id
    customer_id = request.session.get('customer_id')

    if not customer_id:
        return None
    return Customer.objects.filter(pk=customer_id).values_list('apartment_id', flat=True).first()


def _cart_context(request):
    items, subtotal, delivery_fee, grand_total, amount_for_free_delivery, config = _cart_details(
        request, _saved_apartment_id(request)
    )
    amount_for_minimum = (
        max(config.minimum_order_value - subtotal, Decimal('0.00')) if items else Decimal('0.00')
    )
    return {
        'items': items,
        'subtotal': subtotal,
        'delivery_fee': delivery_fee,
        'grand_total': grand_total,
        'amount_for_free_delivery': amount_for_free_delivery,
        'amount_for_minimum': amount_for_minimum,
        'config': config,
    }


def cart_view(request):
    return render(request, 'marketplace/cart.html', _cart_context(request))


@require_POST
def cart_update(request, product_id):
    action = request.POST.get('action', 'inc')
    bulk_option_id_raw = (request.POST.get('bulk_option_id') or '').strip()

    if action == 'inc' and not _get_store_config().is_open:
        return HttpResponseForbidden("Store is closed")

    cart = _get_cart(request)
    key = f'{product_id}:{bulk_option_id_raw}' if bulk_option_id_raw else str(product_id)
    removed_item_name = None

    if key in cart:
        if action == 'inc':
            config = _get_store_config()
            if not config.ghost_stock_enabled:
                product = Product.objects.filter(pk=product_id).first()
                if product:
                    bulk_option = None
                    if bulk_option_id_raw:
                        try:
                            bulk_option = ProductBulkOption.objects.get(
                                id=int(bulk_option_id_raw),
                                product=product,
                            )
                        except (ProductBulkOption.DoesNotExist, ValueError, TypeError):
                            pass
                    stock_error = _ghost_stock_error_for_bulk(
                        product,
                        bulk_option,
                        requested_qty=1,
                        cart=cart,
                        config=config,
                    )
                    if stock_error:
                        return HttpResponse(stock_error, status=409)
            cart[key] = int(cart[key]) + 1
        elif action == 'dec':
            cart[key] = int(cart[key]) - 1
            if cart[key] <= 0:
                del cart[key]
        elif action == 'remove':
            removed_item_name = Product.objects.filter(pk=product_id).values_list('name', flat=True).first()
            del cart[key]

    _save_cart(request, cart)

    response = render(request, 'marketplace/_cart_body.html', _cart_context(request))
    response['HX-Trigger'] = 'cartUpdated'
    if removed_item_name:
        response['HX-Trigger-After-Swap'] = json.dumps({
            'ggmToast': {'message': f'Item {removed_item_name} deleted'},
        })
    return response

@store_open_required
def checkout(request):
    apartment_id = request.POST.get('apartment') or request.GET.get('apartment')
    items, subtotal, delivery_fee, grand_total, amount_for_free_delivery, config = _cart_details(
        request,
        apartment_id,
    )
    if not items:
        messages.warning(request, 'Your cart is empty.')
        return redirect('home')
    if subtotal < config.minimum_order_value:
        messages.error(
            request,
            f'Minimum order value is UGX {config.minimum_order_value:,.0f}. Please add more items.',
        )
        return redirect('cart_view')
    if not config.ghost_stock_enabled:
        pieces_by_product = {}
        for item in items:
            product = item['product']
            entry = pieces_by_product.setdefault(
                product.id, {'product': product, 'pieces': 0},
            )
            entry['pieces'] += item['quantity'] * item['pieces_per_pack']

        violations = []
        for data in pieces_by_product.values():
            product = data['product']
            pieces = data['pieces']
            name = product.parent_group or product.name
            if product.stock_quantity <= 0:
                violations.append(f'{name} is out of stock.')
            elif pieces > product.stock_quantity:
                violations.append(
                    f'Only {int(product.stock_quantity)} pieces of {name} in stock — '
                    f'your cart needs {int(pieces)} pieces.'
                )
        if violations:
            for message in violations:
                messages.error(request, message)
            return redirect('cart_view')

    apartments = Apartment.objects.filter(is_served=True).order_by('name')
    saved_customer = None
    customer_id = request.session.get('customer_id')
    if customer_id:
        try:
            saved_customer = Customer.objects.get(id=customer_id)
        except (Customer.DoesNotExist, ValueError, TypeError):
            request.session.pop('customer_id', None)

    if request.method == 'POST':
        phone = request.POST.get('phone', '').strip()
        name = request.POST.get('name', '').strip()
        apartment_id = request.POST.get('apartment', '').strip()
        unit_number = request.POST.get('unit_number', '').strip()
        payment_method = request.POST.get('payment_method', '').strip()
        note = request.POST.get('note', '').strip()

        apartment = None
        if not phone:
            messages.error(request, 'Please enter your phone number.')
        if not apartment_id:
            messages.error(request, 'Please select your apartment.')
        else:
            try:
                apartment = Apartment.objects.get(pk=apartment_id, is_served=True)
            except (Apartment.DoesNotExist, ValueError, TypeError):
                messages.error(request, 'Please select a valid apartment.')
        if payment_method not in {'cash', 'momo'}:
            messages.error(request, 'Please select a valid payment method.')

        if not phone or apartment is None or payment_method not in {'cash', 'momo'}:
            return render(request, 'marketplace/checkout.html', {
                'items': items,
                'subtotal': subtotal,
                'delivery_fee': delivery_fee,
                'grand_total': grand_total,
                'amount_for_free_delivery': amount_for_free_delivery,
                'config': config,
                'apartments': apartments,
                'form_data': request.POST,
                'item_count': sum(item['quantity'] for item in items),
            })

        with transaction.atomic():
            customer, _ = Customer.objects.update_or_create(
                phone_number=phone,
                defaults={
                    'name': name,
                    'apartment': apartment,
                    'unit_number': unit_number,
                },
            )
            request.session['customer_id'] = customer.id
            
            # Remember which apartment QR code (if any) this visit started from
            qr_apartment_id = Apartment.objects.filter(
                pk=request.session.get('qr_apartment_id'),
            ).values_list('pk', flat=True).first()
            order = Order.objects.create(
                customer=customer,
                status='new',
                payment_method=payment_method,
                total_amount=grand_total,
                delivery_fee=delivery_fee,
                note=note,
                qr_apartment_id=qr_apartment_id,
                qr_source=request.session.get('qr_source', '') if qr_apartment_id else '',
            )

            for item in items:
                OrderItem.objects.create(
                    order=order,
                    product=item['product'],
                    quantity=item['quantity'],
                    price_at_time_of_order=item['unit_price'],
                    bulk_option=item['bulk_option'],
                    bulk_label=item['bulk_label'],
                    pieces_per_pack=item['pieces_per_pack'],
                )

            request.session['cart'] = {}
            request.session.modified = True

        return redirect('order_success', order_id=order.id)

    form_data = {}
    if saved_customer:
        form_data = {
            'phone': saved_customer.phone_number,
            'name': saved_customer.name,
            'apartment': str(saved_customer.apartment.id) if saved_customer.apartment else '',
            'unit_number': saved_customer.unit_number,
        }
        
        # A scanned QR code wins over the saved customer's apartment; otherwise use the saved one.
        preferred_apartment_id = _saved_apartment_id(request)
        if preferred_apartment_id:
            form_data['apartment'] = str(preferred_apartment_id)
            items, subtotal, delivery_fee, grand_total, amount_for_free_delivery, config = _cart_details(
                request,
                str(preferred_apartment_id),
            )

    return render(request, 'marketplace/checkout.html', {
        'items': items,
        'subtotal': subtotal,
        'delivery_fee': delivery_fee,
        'grand_total': grand_total,
        'amount_for_free_delivery': amount_for_free_delivery,
        'config': config,
        'apartments': apartments,
        'form_data': form_data,
        'item_count': sum(item['quantity'] for item in items),
    })


def checkout_summary_partial(request):
    apartment_id = request.GET.get('apartment')
    items, subtotal, delivery_fee, grand_total, amount_for_free_delivery, _config = _cart_details(
        request,
        apartment_id,
    )
    return render(request, 'marketplace/_checkout_summary.html', {
        'items': items,
        'subtotal': subtotal,
        'delivery_fee': delivery_fee,
        'grand_total': grand_total,
        'amount_for_free_delivery': amount_for_free_delivery,
    })


@login_required
def staff_settings(request):
    config = _get_store_config()

    if request.method == 'POST':
        try:
            amount_field = forms.DecimalField(
                max_digits=10,
                decimal_places=2,
                min_value=0,
            )
            values = {
                field: amount_field.clean(request.POST.get(field, ''))
                for field in (
                    'delivery_fee',
                    'free_delivery_threshold',
                    'minimum_order_value',
                )
            }
        except ValidationError:
            messages.error(
                request,
                'Enter valid non-negative amounts with no more than two decimal places.',
            )
        else:
            for field, value in values.items():
                setattr(config, field, value)
            config.closed_message = request.POST.get(
                'closed_message',
                config.closed_message,
            )[:255]
            config.ghost_stock_enabled = request.POST.get('ghost_stock_enabled') == 'on'
            config.shelves_require_photo = request.POST.get('shelves_require_photo') == 'on'
            config.whatsapp_number = re.sub(
                r'\D',
                '',
                request.POST.get('whatsapp_number', ''),
            )[:20]
            config.discover_block_size = int(request.POST.get('discover_block_size', 4) or 4)
            config.save()
            messages.success(request, 'Settings updated successfully.')
            return redirect('staff_settings')

    return render(request, 'marketplace/staff_settings.html', {'config': config})


@login_required
@require_POST
def staff_upload_stock(request):
    stock_file = request.FILES.get('stock_file')
    if stock_file is None:
        messages.error(request, 'No file uploaded.')
        return redirect('staff_settings')
    if not stock_file.name.lower().endswith('.xlsx'):
        messages.error(request, 'Please upload an Excel (.xlsx) file.')
        return redirect('staff_settings')

    try:
        workbook = openpyxl.load_workbook(
            stock_file,
            data_only=True,
            read_only=True,
        )
    except (BadZipFile, InvalidFileException, OSError, ValueError) as exc:
        logger.warning('Unable to open uploaded stock workbook: %s', exc)
        messages.error(request, 'Could not read the uploaded Excel file.')
        return redirect('staff_settings')

    try:
        try:
            worksheet = workbook['StockSummary']
        except KeyError:
            messages.error(
                request,
                "The uploaded file must contain a 'StockSummary' worksheet.",
            )
            return redirect('staff_settings')

        header_row = None
        for row_number, row in enumerate(
            worksheet.iter_rows(min_row=1, max_row=30, values_only=True),
            start=1,
        ):
            if row and str(row[0]).strip() == 'Product Code':
                header_row = row_number
                break

        if header_row is None:
            messages.error(
                request,
                "Could not find 'Product Code' header in the uploaded file.",
            )
            return redirect('staff_settings')

        stock_data = {}
        skipped_count = 0
        quantity_field = forms.DecimalField(max_digits=10, decimal_places=2)
        for row in worksheet.iter_rows(
            min_row=header_row + 1,
            values_only=True,
        ):
            if not row or len(row) <= 3:
                continue

            code = row[0]
            if code is None or not str(code).strip():
                continue

            product_code = str(code).strip()
            if product_code.startswith(('Product Group', 'Total')):
                continue

            raw_quantity = row[3]
            if isinstance(raw_quantity, str):
                raw_quantity = raw_quantity.replace(',', '').strip()
            if raw_quantity in (None, ''):
                skipped_count += 1
                continue

            try:
                quantity = quantity_field.clean(raw_quantity)
            except (ValidationError, InvalidOperation, TypeError, ValueError):
                skipped_count += 1
                continue
            stock_data[product_code] = quantity
    finally:
        workbook.close()

    updated_products = []
    with transaction.atomic():
        products = Product.objects.filter(code__in=stock_data)
        for product in products:
            new_quantity = stock_data[product.code]
            new_is_active = (
                False if new_quantity <= 0 else not product.manually_disabled
            )
            if (
                product.stock_quantity != new_quantity
                or product.is_active != new_is_active
            ):
                product.stock_quantity = new_quantity
                product.is_active = new_is_active
                updated_products.append(product)

        if updated_products:
            Product.objects.bulk_update(
                updated_products,
                ['stock_quantity', 'is_active'],
                batch_size=500,
            )

    messages.success(
        request,
        f'Successfully updated stock for {len(updated_products)} products.',
    )
    if skipped_count:
        messages.warning(
            request,
            f'Skipped {skipped_count} stock row(s) with invalid quantities.',
        )
    return redirect('staff_settings')


def order_success(request, order_id):
    customer_id = request.session.get('customer_id')
    if not customer_id:
        return redirect('home')
    order = get_object_or_404(Order, id=order_id, customer_id=customer_id)
    return render(request, 'marketplace/order_success.html', {
        'order': order,
        'config': _get_store_config(),
        'whatsapp_message': f'Hi GGM Store, I need help with order #{order.id}',
    })


def customer_orders(request):
    customer_id = request.session.get('customer_id')
    if not customer_id:
        messages.info(request, 'Please place an order to see your order history.')
        return redirect('home')

    try:
        customer = Customer.objects.get(id=customer_id)
    except (Customer.DoesNotExist, ValueError, TypeError):
        request.session.pop('customer_id', None)
        messages.info(request, 'Please place an order to see your order history.')
        return redirect('home')

    orders = list(
        Order.objects.filter(customer=customer)
        .order_by('-created_at')
        .prefetch_related('items__product')
    )
    active_statuses = ('new', 'confirmed', 'packed')
    past_orders = [order for order in orders if order.status not in active_statuses]
    show_buy_again_reminder = (
        any(order.items.all() for order in past_orders)
        and not customer.has_used_buy_again
        and not customer.buy_again_reminder_dismissed
        and not request.session.get('buy_again_reminder_seen')
    )
    if show_buy_again_reminder:
        request.session['buy_again_reminder_seen'] = True

    return render(request, 'marketplace/customer_orders.html', {
        'customer': customer,
        'orders': orders,
        'active_orders': [order for order in orders if order.status in active_statuses],
        'past_orders': past_orders,
        'show_buy_again_reminder': show_buy_again_reminder,
    })


@require_POST
def dismiss_buy_again_reminder(request):
    customer_id = request.session.get('customer_id')
    if not customer_id:
        return redirect('home')

    try:
        customer = Customer.objects.get(pk=customer_id)
    except (Customer.DoesNotExist, ValueError, TypeError):
        request.session.pop('customer_id', None)
        return redirect('home')

    Customer.objects.filter(pk=customer.pk).update(
        buy_again_reminder_dismissed=True,
    )
    return redirect('customer_orders')


@require_POST
def buy_again(request, order_id):
    customer_id = request.session.get('customer_id')
    if not customer_id:
        return HttpResponseForbidden('Customer session required')

    try:
        customer = Customer.objects.get(pk=customer_id)
    except (Customer.DoesNotExist, ValueError, TypeError):
        request.session.pop('customer_id', None)
        return HttpResponseForbidden('Customer session expired')

    order = get_object_or_404(
        Order.objects.prefetch_related('items__product', 'items__bulk_option'),
        pk=order_id,
        customer=customer,
    )
    if order.status in ('new', 'confirmed', 'packed'):
        return HttpResponse('Only past orders can be reordered', status=409)

    order_items = list(order.items.all())
    if not order_items:
        return HttpResponse('This order has no items to reorder', status=409)

    Customer.objects.filter(pk=customer.pk).update(has_used_buy_again=True)
    items = []
    for order_item in order_items:
        product = order_item.product
        if not product:
            return HttpResponse(
                'A product from this order is no longer available',
                status=409,
            )
        if not product.is_active or product.manually_disabled:
            return HttpResponse(
                f'{product.parent_group or product.name} is unavailable',
                status=409,
            )

        quantity = order_item.quantity
        if quantity <= 0 or quantity != quantity.to_integral_value():
            return HttpResponse(
                f'{product.parent_group or product.name} has a quantity that cannot be reordered',
                status=409,
            )

        bulk_option = order_item.bulk_option
        if order_item.bulk_label and (
            not bulk_option or not bulk_option.is_active
        ):
            return HttpResponse(
                f'{order_item.bulk_label} packaging for '
                f'{product.parent_group or product.name} is unavailable',
                status=409,
            )

        entry = {
            'product_id': product.pk,
            'qty': int(quantity),
        }
        if bulk_option:
            entry['bulk_option_id'] = bulk_option.pk
        items.append(entry)

    response = _add_cart_items(
        request,
        items,
        success_message=f'Added items from Order #{order.pk} to your cart',
    )
    if request.headers.get('HX-Request') == 'true':
        return response

    if response.status_code == 200:
        messages.success(
            request,
            f'Added items from Order #{order.pk} to your cart',
        )
    else:
        messages.error(request, response.content.decode('utf-8'))
    return redirect('customer_orders')


def customer_order_detail(request, order_id):
    customer_id = request.session.get('customer_id')
    if not customer_id:
        return redirect('home')

    try:
        order = get_object_or_404(
            Order.objects.prefetch_related('items__product'),
            id=order_id,
            customer_id=customer_id,
        )
    except (ValueError, TypeError):
        request.session.pop('customer_id', None)
        return redirect('home')

    if request.headers.get('HX-Request') == 'true':
        return render(
            request,
            'marketplace/_order_status_partial.html',
            {'order': order},
        )

    return render(request, 'marketplace/customer_order_detail.html', {
        'order': order,
        'config': _get_store_config(),
        'whatsapp_message': f'Hi GGM Store, I need help with order #{order.id}',
    })


def product_request(request):
    source_query = request.GET.get('q', '').strip()[:255]
    if request.method == 'POST':
        source_query = request.POST.get('source_query', '').strip()[:255]
        form = ProductRequestForm(request.POST, request.FILES)
        if form.is_valid():
            product_request_item = form.save(commit=False)
            product_request_item.source_query = source_query
            product_request_item.save()
            messages.success(request, 'Thanks — your product request has been sent to our team.')
            return redirect('product_request')
    else:
        form = ProductRequestForm(initial={'name': source_query})

    return render(request, 'marketplace/product_request.html', {
        'form': form,
        'source_query': source_query,
    })


@staff_member_required
def staff_product_demand(request):
    query = request.GET.get('q', '').strip()[:255]
    tab = request.GET.get('tab', 'searches')
    if tab not in ('searches', 'requests'):
        tab = 'searches'

    searches = SearchDemand.objects.all()
    product_requests = ProductRequest.objects.all()
    if query:
        searches = searches.filter(query__icontains=query)
        product_requests = product_requests.filter(
            Q(name__icontains=query) | Q(description__icontains=query)
        )

    status_filter = request.GET.get('status', '')
    valid_statuses = {value for value, _label in ProductRequest.STATUS_CHOICES}
    if status_filter in valid_statuses:
        product_requests = product_requests.filter(status=status_filter)
    else:
        status_filter = ''

    search_page = Paginator(searches, 25).get_page(request.GET.get('search_page'))
    requests_page = Paginator(product_requests, 25).get_page(request.GET.get('requests_page'))
    return render(request, 'marketplace/staff_product_demand.html', {
        'active_tab': tab,
        'query': query,
        'status_filter': status_filter,
        'status_choices': ProductRequest.STATUS_CHOICES,
        'search_page': search_page,
        'requests_page': requests_page,
    })


@staff_member_required
@require_POST
def staff_update_product_request(request, request_id):
    product_request_item = get_object_or_404(ProductRequest, pk=request_id)
    status = request.POST.get('status', '')
    valid_statuses = {value for value, _label in ProductRequest.STATUS_CHOICES}
    if status not in valid_statuses:
        messages.error(request, 'Choose a valid request status.')
    else:
        product_request_item.status = status
        product_request_item.save(update_fields=['status', 'updated_at'])
        messages.success(request, 'Product request status updated.')
    return redirect(f'{reverse("staff_product_demand")}?tab=requests')


@login_required
def staff_orders(request):
    status = request.GET.get('status', 'new')
    valid_statuses = {'new', 'confirmed', 'packed', 'delivered', 'all'}
    if status not in valid_statuses:
        status = 'new'

    orders = Order.objects.select_related(
        'customer', 'customer__apartment'
    ).prefetch_related('items__product')
    if status != 'all':
        orders = orders.filter(status=status)
    orders = orders.order_by('-created_at')

    context = {
        'status': status,
        'orders': orders,
        'new_count': Order.objects.filter(status='new').count(),
        'confirmed_count': Order.objects.filter(status='confirmed').count(),
        'packed_count': Order.objects.filter(status='packed').count(),
        'delivered_count': Order.objects.filter(status='delivered').count(),
        'config': _get_store_config(),
    }
    template = (
        'marketplace/_staff_order_list.html'
        if request.headers.get('HX-Request') == 'true'
        else 'marketplace/staff_orders.html'
    )
    response = render(request, template, context)
    if request.headers.get('HX-Request') == 'true':
        response['HX-Trigger-After-Swap'] = json.dumps({
            'staffOrdersUpdated': {'newCount': context['new_count']},
        })
    return response


@staff_member_required
@require_POST
def staff_toggle_store_status(request):
    config = _get_store_config()
    config.is_open = not config.is_open
    config.save(update_fields=['is_open'])
    return render(
        request,
        'marketplace/_store_status_banner.html',
        {'config': config},
    )


@login_required
def staff_order_detail(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    status_to_notify = {
        'new': 'confirmed',
        'packed': 'packed',
    }.get(order.status)
    customer_name = order.customer.name or 'there'
    whatsapp_message = ''
    if status_to_notify == 'confirmed':
        whatsapp_message = (
            f'Hi {customer_name}, your order #{order.id} at GGM Store has '
            f'been confirmed and is being packed! Total to pay: '
            f'UGX {order.total_amount:,.0f}'
        )
    elif status_to_notify == 'packed':
        whatsapp_message = (
            f'Hi {customer_name}, your order #{order.id} from GGM Store is '
            f'on the way! The driver is carrying it. Total to pay: '
            f'UGX {order.total_amount:,.0f}'
        )
    customer_whatsapp_number = re.sub(r'\D', '', order.customer.phone_number)
    if customer_whatsapp_number.startswith('0'):
        customer_whatsapp_number = f'256{customer_whatsapp_number[1:]}'
    return render(request, 'marketplace/staff_order_detail.html', {
        'order': order,
        'config': _get_store_config(),
        'status_to_notify': status_to_notify,
        'whatsapp_message': whatsapp_message,
        'customer_whatsapp_number': customer_whatsapp_number,
    })


@staff_member_required
@require_POST
def log_whatsapp_notification(request, order_id, status_sent):
    if status_sent not in {'confirmed', 'packed'}:
        return HttpResponse(status=400)

    order = get_object_or_404(Order, id=order_id)
    if status_sent == 'confirmed' and order.status != 'new':
        return HttpResponse(status=409)
    if status_sent == 'packed' and order.status != 'packed':
        return HttpResponse(status=409)

    WhatsAppNotificationLog.objects.create(
        order=order,
        status_sent=status_sent,
    )
    return HttpResponse(status=204)


@login_required
@require_POST
def staff_modify_order_item(request, order_id, item_id, action):
    order = get_object_or_404(Order, id=order_id)
    item = get_object_or_404(OrderItem, id=item_id, order=order)

    if action == 'inc':
        item.quantity += 1
        item.save()
    elif action == 'dec':
        item.quantity -= 1
        if item.quantity <= 0:
            item.delete()
        else:
            item.save()
    elif action == 'remove':
        item.delete()
    else:
        return HttpResponse(status=400)

    _recalculate_order(order)

    _send_push_to_customer(
        customer=order.customer,
        title='Your order was updated',
        body=(
            f"We made a change to your order #{order.id} due to stock availability. "
            f"Your new total is UGX {order.total_amount:,.0f}."
        ),
        url=f'/my-orders/{order.id}/',
    )

    return render(request, 'marketplace/_staff_order_items.html', {'order': order})


@login_required
def staff_search_substitute(request, order_id):
    q = request.GET.get('q', '').strip()
    results = []
    if q:
        results = Product.objects.filter(
            Q(name__icontains=q) | Q(code__icontains=q),
            is_active=True,
            selling_price__gt=0,
        )[:10]

    order = get_object_or_404(Order, id=order_id)
    return render(
        request,
        'marketplace/_staff_substitute_search.html',
        {'results': results, 'order': order, 'q': q},
    )


@login_required
@require_POST
def staff_add_substitute(request, order_id, product_id):
    order = get_object_or_404(Order, id=order_id)
    product = get_object_or_404(Product, id=product_id)

    existing_item = order.items.filter(product=product).first()
    if existing_item:
        existing_item.quantity += 1
        existing_item.save()
    else:
        OrderItem.objects.create(
            order=order,
            product=product,
            quantity=1,
            price_at_time_of_order=product.selling_price,
        )

    _recalculate_order(order)
    _send_push_to_customer(
        customer=order.customer,
        title='Your order was updated',
        body=(
            f"We added {product.name} to your order #{order.id}. "
            f"Your new total is UGX {order.total_amount:,.0f}."
        ),
        url=f'/my-orders/{order.id}/',
    )

    return render(request, 'marketplace/_staff_order_items.html', {'order': order})


@login_required
@require_POST
def staff_order_action(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    action_statuses = {
        'confirm': 'confirmed',
        'packed': 'packed',
        'delivered': 'delivered',
        'cancel': 'cancelled',
    }
    action = request.POST.get('action')
    if action not in action_statuses:
        messages.error(request, 'Please select a valid order action.')
        return redirect('staff_order_detail', order_id=order.id)

    update_fields = ['status', 'updated_at']
    order.status = action_statuses[action]
    if action == 'confirm':
        payment_method = request.POST.get('payment_method')
        if payment_method:
            if payment_method not in {'cash', 'momo'}:
                messages.error(request, 'Please select a valid payment method.')
                return redirect('staff_order_detail', order_id=order.id)
            order.payment_method = payment_method
            update_fields.append('payment_method')
    order.save(update_fields=update_fields)

    if action == 'confirm':
        _send_push_to_customer(
            customer=order.customer,
            title='Order Confirmed!',
            body=(
                f"Hi {order.customer.name or 'there'}, your order #{order.id} "
                'has been confirmed and is being packed.'
            ),
            url=f'/my-orders/{order.id}/',
        )
    elif action == 'packed':
        _send_push_to_customer(
            customer=order.customer,
            title='Order is on the way! 🚚',
            body=(
                f'Your order #{order.id} is out for delivery. Please have '
                f'UGX {order.total_amount:,.0f} ready.'
            ),
            url=f'/my-orders/{order.id}/',
        )

    return redirect('staff_order_detail', order_id=order.id)


@login_required
def staff_stock(request):
    q = request.GET.get('q', '').strip()
    filter_type = request.GET.get('filter', '')
    products = Product.objects.all().order_by('name')
    if q:
        products = products.filter(
            Q(name__icontains=q) | Q(code__icontains=q)
        )

    if filter_type == 'low_stock':
        products = products.filter(
            is_active=True,
            stock_quantity__lte=F('low_stock_threshold'),
        ).order_by('stock_quantity', 'name')
    elif q:
        products = products[:50]

    return render(request, 'marketplace/staff_stock.html', {
        'products': products,
        'q': q,
        'filter_type': filter_type,
    })


@login_required
@require_POST
def staff_toggle_stock(request, product_id):
    product = get_object_or_404(Product, id=product_id)
    if product.manually_disabled:
        product.manually_disabled = False
        product.is_active = product.stock_quantity > 0
    else:
        product.manually_disabled = True
        product.is_active = False
    product.save(update_fields=['manually_disabled', 'is_active'])
    return render(request, 'marketplace/_staff_product_row.html', {'product': product})


@login_required
def staff_order_slip(request, order_id):
    order = get_object_or_404(
        Order.objects.select_related(
            'customer', 'customer__apartment'
        ).prefetch_related('items__product'),
        id=order_id,
    )
    return render(request, 'marketplace/staff_order_slip.html', {'order': order})


def service_worker(request):
    sw_path = settings.BASE_DIR / 'static' / 'sw.js'
    if not sw_path.exists():
        raise Http404
    response = FileResponse(sw_path.open('rb'), content_type='application/javascript')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache'
    return response


@require_POST
def save_push_subscription(request):
    if request.content_type != 'application/json':
        return JsonResponse(
            {'status': 'error', 'message': 'Expected application/json.'},
            status=415,
        )
    if len(request.body) > 4096:
        return JsonResponse(
            {'status': 'error', 'message': 'Subscription payload is too large.'},
            status=400,
        )

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse(
            {'status': 'error', 'message': 'Invalid JSON.'},
            status=400,
        )
    if not isinstance(data, dict):
        return JsonResponse(
            {'status': 'error', 'message': 'Invalid subscription data.'},
            status=400,
        )

    endpoint = data.get('endpoint')
    keys = data.get('keys')
    if not isinstance(endpoint, str) or not isinstance(keys, dict):
        return JsonResponse(
            {'status': 'error', 'message': 'Missing subscription keys.'},
            status=400,
        )

    p256dh = keys.get('p256dh')
    auth = keys.get('auth')
    if (
        not endpoint
        or len(endpoint) > 500
        or not isinstance(p256dh, str)
        or not 1 <= len(p256dh) <= 200
        or not isinstance(auth, str)
        or not 1 <= len(auth) <= 100
    ):
        return JsonResponse(
            {'status': 'error', 'message': 'Missing or invalid subscription keys.'},
            status=400,
        )

    try:
        URLValidator(schemes=['https'])(endpoint)
    except ValidationError:
        return JsonResponse(
            {'status': 'error', 'message': 'Invalid subscription endpoint.'},
            status=400,
        )

    customer_id = request.session.get('customer_id')
    customer = (
        Customer.objects.filter(id=customer_id).first()
        if customer_id
        else None
    )
    PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            'p256dh': p256dh,
            'auth': auth,
            'customer': customer,
        },
    )
    return JsonResponse({'status': 'success'})


@staff_member_required
def owner_dashboard(request):
    today = timezone.localdate()
    date_str = request.GET.get('date')
    try:
        selected_date = datetime.strptime(date_str, '%Y-%m-%d').date() if date_str else today
    except ValueError:
        selected_date = today

    day_orders = Order.objects.filter(
        created_at__date=selected_date,
    ).exclude(status='cancelled')

    total_orders = day_orders.count()
    total_revenue = day_orders.aggregate(total=Sum('total_amount'))['total'] or 0
    avg_order_value = total_revenue / total_orders if total_orders else 0

    cash_orders = day_orders.filter(payment_method='cash').count()
    momo_orders = day_orders.filter(payment_method='momo').count()
    top_products = OrderItem.objects.filter(
        order__in=day_orders,
        product__isnull=False,
    ).values(
        'product__name',
    ).annotate(
        total_qty=Sum('quantity'),
    ).order_by('-total_qty', 'product__name')[:5]

    seven_days_ago = selected_date - timedelta(days=6)
    trend_data = Order.objects.filter(
        created_at__date__gte=seven_days_ago,
        created_at__date__lte=selected_date,
    ).exclude(
        status='cancelled',
    ).values(
        'created_at__date',
    ).annotate(
        daily_revenue=Sum('total_amount'),
    ).order_by('created_at__date')
    trend_revenue_by_date = {
        item['created_at__date']: item['daily_revenue']
        for item in trend_data
    }
    seven_day_trend = [
        {
            'date': day,
            'revenue': trend_revenue_by_date.get(day, 0),
            'is_selected': day == selected_date,
        }
        for day in (
            seven_days_ago + timedelta(days=offset)
            for offset in range(7)
        )
    ]
    max_trend_revenue = max(
        (day['revenue'] for day in seven_day_trend),
        default=0,
    ) or 1

    # Outreach (QR codes) and real delivery times, over the last N days ending on the selected date
    outreach_days = clean_range(request.GET.get('qr_days'))
    window_start, window_end = window(selected_date, outreach_days)
    outreach = outreach_stats(window_start, window_end)
    delivery_times = delivery_time_stats(window_start, window_end)

    recent_orders = day_orders.select_related(
        'customer',
    ).order_by('-created_at')[:10]

    low_stock_products = Product.objects.filter(
        is_active=True,
        stock_quantity__lte=F('low_stock_threshold'),
    ).order_by('stock_quantity', 'name')[:5]

    return render(request, 'marketplace/owner_dashboard.html', {
        'selected_date': selected_date,
        'today_date': today,
        'yesterday_date': today - timedelta(days=1),
        'is_today': selected_date == today,
        'total_orders': total_orders,
        'total_revenue': total_revenue,
        'avg_order_value': avg_order_value,
        'cash_orders': cash_orders,
        'momo_orders': momo_orders,
        'top_products': top_products,
        'low_stock_products': low_stock_products,
        'recent_orders': recent_orders,
        'seven_day_trend': seven_day_trend,
        'max_trend_revenue': max_trend_revenue,
        'outreach': outreach,
        'outreach_days': outreach_days,
        'outreach_ranges': RANGE_CHOICES,
        'delivery_times': delivery_times,
    })


@login_required
def staff_manifest(request):
    today = timezone.localdate()
    orders = Order.objects.filter(
        created_at__date=today,
        status__in=['confirmed', 'packed'],
    ).select_related(
        'customer',
        'customer__apartment',
    ).order_by(
        'customer__apartment__name',
        'id',
    )
    totals = orders.aggregate(
        cash_to_collect=Sum('total_amount', filter=Q(payment_method='cash')),
        momo_to_collect=Sum('total_amount', filter=Q(payment_method='momo')),
    )

    return render(request, 'marketplace/staff_manifest.html', {
        'orders': orders,
        'today': today,
        'cash_to_collect': totals['cash_to_collect'] or 0,
        'momo_to_collect': totals['momo_to_collect'] or 0,
        'total_orders': orders.count(),
    })


def product_detail(request, product_id):
    product = get_object_or_404(
        Product.objects.select_related('unit'),
        id=product_id,
    )
    if product.parent_group:
        variants = Product.objects.filter(
            Q(parent_group=product.parent_group)
            & (Q(is_active=True) | Q(pk=product.pk))
        ).select_related('unit').order_by('selling_price')
    else:
        variants = [product]

    return render(request, 'marketplace/product_detail.html', {
        'product': product,
        'variants': variants,
        'config': _get_store_config(),
    })


def product_variant_partial(request, product_id):
    product = get_object_or_404(
        Product.objects.select_related('unit'),
        id=product_id,
    )
    bulk_id = request.GET.get('bulk_id')
    if bulk_id:
        try:
            bulk_option = ProductBulkOption.objects.get(id=int(bulk_id), product=product)
            # If the bulk option has its own image, use it for the hero swap
            if bulk_option.image:
                product.image = bulk_option.image
        except (ProductBulkOption.DoesNotExist, ValueError, TypeError):
            pass

    return render(request, 'marketplace/_product_variant_detail.html', {
        'product': product,
        'config': _get_store_config(),
    })