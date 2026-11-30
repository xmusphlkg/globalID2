"""Select bounded historical slices alongside routine source checks."""

def revision_batch(ordered, limit, cycle):
    """Keep the latest head and rotate older reports in original catalogue order.

    The caller supplies newest-first reports. An explicit/manual request retains
    its original limit. Index the historical tail from the oldest end so a new
    weekly publication does not move every outstanding historical slot.
    """
    if limit is None:
        return list(ordered)
    limit = int(limit)
    if limit < 1:
        raise ValueError("Report limit must be positive")
    if cycle is None or len(ordered) <= limit:
        return list(ordered[:limit])
    if limit == 1:
        if cycle % 2 == 0:
            return list(ordered[:1])
        return [ordered[-1 - (cycle // 2) % (len(ordered) - 1)]]
    width = max(1, limit // 3)
    head = limit - width
    archive = len(ordered) - head
    offset = int(cycle) * width
    positions = sorted(len(ordered) - 1 - (offset + i) % archive for i in range(width))
    return [*ordered[:head], *(ordered[i] for i in positions)]


def archive_year_window(first_year, recent_year, cycle):
    """Use every fourth scheduled collection for one older source year.

    The tail pass advances independently of the chosen year so a per-report
    cap can rotate through *every* link in that year on successive visits.
    """
    historical_years = recent_year - first_year
    if cycle is None or historical_years <= 0:
        return recent_year, None, cycle
    sweep, slot = divmod(cycle, 4)
    if slot < 3:
        return recent_year, None, 3 * sweep + slot
    catalog_pass, offset = divmod(sweep, historical_years)
    year = first_year + offset
    return year, year, catalog_pass


def revisit_month(months, first_year, cycle):
    """Add one older month without expanding a sparse API request into decades."""
    recent = sorted(set(months))
    if cycle is None or not recent:
        return recent
    year, month = recent[0]
    first_index = 12 * first_year
    count = 12 * year + month - 1 - first_index
    if count <= 0:
        return recent
    year, zero_based_month = divmod(first_index + cycle % count, 12)
    return sorted({*recent, (year, zero_based_month + 1)})
