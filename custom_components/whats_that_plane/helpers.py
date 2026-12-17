def _get_path(data, path, default=None):
    """Retrieve a nested value without recursively traversing the data."""
    for part in path.split("/"):
        if isinstance(data, dict):
            if part not in data:
                return default
            data = data[part]
        elif isinstance(data, (list, tuple)):
            try:
                data = data[int(part)]
            except (ValueError, TypeError, IndexError):
                return default
        else:
            return default
    return data
