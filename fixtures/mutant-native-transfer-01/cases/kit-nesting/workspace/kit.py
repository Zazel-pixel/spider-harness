from quantities import positive_count


def expand_kit(name, catalogue):
    if name not in catalogue:
        raise ValueError('unknown_kit')
    result = {}
    for component, count in catalogue[name]:
        result[component] = result.get(component, 0) + positive_count(count)
    return list(result.items())
