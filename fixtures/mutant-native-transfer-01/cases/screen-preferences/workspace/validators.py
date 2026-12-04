def valid(key, value):
    if key == 'zoom':
        return isinstance(value, int) and 75 <= value <= 200
    return isinstance(value, bool)
