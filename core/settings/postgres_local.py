import os

import dj_database_url
from django.core.exceptions import ImproperlyConfigured

from .dev import *


database_url = os.getenv('LOCAL_DATABASE_URL')
if not database_url:
    raise ImproperlyConfigured(
        'Set LOCAL_DATABASE_URL in .env to use the local PostgreSQL settings.'
    )

DATABASES = {
    'default': dj_database_url.parse(
        database_url,
        conn_max_age=60,
        conn_health_checks=True,
    )
}
