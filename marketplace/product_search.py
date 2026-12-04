import unicodedata


def normalize_search_text(value):
    normalized = unicodedata.normalize('NFKD', value or '').casefold()
    return ''.join(character for character in normalized if character.isalnum())
