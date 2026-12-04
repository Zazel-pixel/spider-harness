from validators import valid


def build(defaults, device, session):
    result = {}
    for key in defaults:
        chosen = session.get(key) or device.get(key) or defaults[key]
        if not valid(key, chosen):
            raise ValueError('bad_option')
        result[key] = chosen
    return result
