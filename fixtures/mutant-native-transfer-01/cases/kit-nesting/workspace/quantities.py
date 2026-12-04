def positive_count(value):
    if not isinstance(value, int) or value <= 0:
        raise ValueError('bad_count')
    return value
